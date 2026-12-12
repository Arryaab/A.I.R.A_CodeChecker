"""
A.I.R.A. Verdict Agent — an LLM repair loop on top of the A.I.R.A. verification pipeline.
============================================================================================

What it does
------------
A.I.R.A. (AI Release Assurance) verifies AI-generated code changes and returns one of
three verdicts — ``AUTO_APPROVE``, ``REVIEW`` or ``BLOCK`` — based on its six
verification controls (see README.md: C1 Syntax & AST Integrity, C2 Test Suite,
C3 Hidden Invariants, C4 Regression Suite, C5 Mutation Resistance, C6 Security
AST Guardrails). Until now the pipeline stopped at the verdict: a human had to
read the evidence, fix the code, and re-submit it.

This module closes that loop. When a check comes back ``REVIEW`` or ``BLOCK``,
the agent:

1.  **Explains** the verdict in plain language (which controls failed and why).
2.  **Proposes** a concrete code fix — a full replacement file, not a vague hint.
3.  **Applies** the fix and **re-runs the checker** (the same verdict pipeline).
4.  Loops up to ``max_attempts`` (default 3), then reports the final verdict.
    It never upgrades a verdict by itself: only the checker can change a verdict.

How it fits the existing repo
-----------------------------
* The checker is injected, so the agent works with whatever verification the
  caller already has:
    - ``LocalChecker`` (built in) mirrors controls C1 (AST syntax) and C6
      (security AST scan) and runs the snippet, so the loop is demonstrable
      anywhere, with no Docker and no API key.
    - ``AiraApiChecker`` talks to a running A.I.R.A. service
      (``POST /api/projects/{id}/verify``) — the real Docker-sandbox pipeline
      from ``aegis/api/service.py``. Set ``AIRA_API_URL``.
    - Any callable returning a :class:`VerdictReport` can be passed as
      ``checker=``.
* The fixer is layered: LangChain ``ChatOpenAI`` first (the Floneo stack),
  then the ``openai`` SDK directly, then a deterministic
  :class:`HeuristicFixer` so the loop still runs — and is still testable —
  without a key. The result always records which fixer was used, so a demo
  can never be mistaken for a live LLM run.

Usage
-----
    # Needs an OpenAI key for the live LLM step:
    export OPENAI_API_KEY="sk-..."
    python aira_verdict_agent.py --file buggy.py

    # No key? The heuristic fallback still runs the full loop:
    python aira_verdict_agent.py --code "eval(user_input)"

    # Built-in demo (three classic failure modes):
    python aira_verdict_agent.py --demo

Drop-in: copy this file to ``aegis/agent/verdict_agent.py`` in the repo and add
``langchain-openai`` to the ``ai`` optional-dependency group in ``pyproject.toml``.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import urllib.request
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

__all__ = [
    "Verdict",
    "VerdictReport",
    "AgentStep",
    "AgentResult",
    "LocalChecker",
    "AiraApiChecker",
    "HeuristicFixer",
    "LLMFixer",
    "VerdictAgent",
    "check_code",
    "run_agent",
]

# ---------------------------------------------------------------------------
# Verdicts — the same three policy buckets A.I.R.A. already returns.
# ---------------------------------------------------------------------------


class Verdict(str, Enum):
    AUTO_APPROVE = "AUTO_APPROVE"
    REVIEW = "REVIEW"
    BLOCK = "BLOCK"


@dataclass
class VerdictReport:
    """One checker's verdict, in the shape the A.I.R.A. API returns."""

    verdict: Verdict
    failed_controls: list[str] = field(default_factory=list)
    passed_controls: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)  # human-readable findings
    summary: str = ""

    def to_dict(self) -> dict:
        return {
            "verdict": self.verdict.value,
            "failed_controls": self.failed_controls,
            "passed_controls": self.passed_controls,
            "evidence": self.evidence,
            "summary": self.summary,
        }


@dataclass
class AgentStep:
    """One turn of the explain -> fix -> re-check loop."""

    attempt: int
    action: str  # "explain" | "propose_fix" | "recheck"
    detail: str
    verdict_after: Verdict | None = None


@dataclass
class AgentResult:
    original_verdict: Verdict
    final_verdict: Verdict
    final_code: str
    explanation: str
    steps: list[AgentStep] = field(default_factory=list)
    attempts_used: int = 0
    fixed: bool = False
    fixer_used: str = ""  # "langchain-openai" | "openai-sdk" | "heuristic"
    llm_used: bool = False

    def to_dict(self) -> dict:
        return {
            "original_verdict": self.original_verdict.value,
            "final_verdict": self.final_verdict.value,
            "fixed": self.fixed,
            "attempts_used": self.attempts_used,
            "fixer_used": self.fixer_used,
            "llm_used": self.llm_used,
            "explanation": self.explanation,
            "final_code": self.final_code,
            "steps": [
                {
                    "attempt": s.attempt,
                    "action": s.action,
                    "detail": s.detail,
                    "verdict_after": s.verdict_after.value if s.verdict_after else None,
                }
                for s in self.steps
            ],
        }


# ---------------------------------------------------------------------------
# Checker 1: LocalChecker — mirrors A.I.R.A. controls C1 + C6, plus a run.
# No Docker, no network. Used for demos and tests; never a substitute for
# the sandboxed pipeline on real, untrusted code.
# ---------------------------------------------------------------------------

# C6 patterns: (AST node / call name, finding, control)
_DANGEROUS_CALLS = {
    "eval": "call to eval() executes arbitrary code (CWE-94)",
    "exec": "call to exec() executes arbitrary code (CWE-94)",
    "__import__": "dynamic import via __import__() bypasses static review",
    "os.system": "os.system() runs a shell command (CWE-78, command injection)",
    "os.popen": "os.popen() runs a shell command (CWE-78, command injection)",
    "subprocess.call": "subprocess.call() with shell=True runs a shell command",
    "subprocess.Popen": "subprocess.Popen() with shell=True runs a shell command",
    "input": None,  # not dangerous on its own; only flagged with open()/eval()
}

_SECRET_RE = re.compile(
    r"""(?i)(api[_-]?key|password|passwd|secret|token)\s*=\s*['"][^'"]{8,}['"]"""
)


def _dotted_name(node: ast.AST) -> str:
    """'os.system' for ``os.system(...)``; '' otherwise."""
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


class LocalChecker:
    """Deterministic stand-in for the A.I.R.A. verify pipeline.

    C1: the snippet must parse (``ast.parse``). A syntax error is a BLOCK.
    C6: AST scan for dangerous calls, path traversal and leaked secrets.
        Any hit is a BLOCK; a bare ``except:`` or a risky-but-not-blocked
        pattern is a REVIEW.
    Run: the snippet is executed in a subprocess with a short timeout and
        empty input; a crash is a BLOCK (it would fail C2, the test suite).
    """

    def __init__(self, timeout_seconds: float = 5.0):
        self.timeout_seconds = timeout_seconds

    def __call__(self, code: str) -> VerdictReport:
        return self.check(code)

    def check(self, code: str) -> VerdictReport:
        evidence: list[str] = []
        failed: list[str] = []
        passed: list[str] = []

        # ---- C1: Syntax & AST Integrity -----------------------------------
        try:
            tree = ast.parse(code)
        except SyntaxError as exc:
            return VerdictReport(
                verdict=Verdict.BLOCK,
                failed_controls=["C1"],
                evidence=[
                    f"C1 SyntaxError at line {exc.lineno}: {exc.msg} "
                    f"({exc.text.strip() if exc.text else ''})"
                ],
                summary="Code does not parse; blocked at control C1.",
            )
        passed.append("C1")

        # ---- C6: Security AST Guardrails ----------------------------------
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _dotted_name(node.func)
                if name in _DANGEROUS_CALLS and _DANGEROUS_CALLS[name]:
                    # subprocess.* is only dangerous with shell=True
                    if name.startswith("subprocess"):
                        if any(
                            kw.arg == "shell"
                            and isinstance(kw.value, ast.Constant)
                            and kw.value.value is True
                            for kw in node.keywords
                        ):
                            failed.append("C6")
                            evidence.append(f"C6 Security: {_DANGEROUS_CALLS[name]}")
                    else:
                        failed.append("C6")
                        evidence.append(f"C6 Security: {_DANGEROUS_CALLS[name]}")
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                failed.append("C6")
                evidence.append(
                    "C6 Review: bare 'except:' swallows every error, "
                    "including KeyboardInterrupt — catch a specific exception."
                )
        for match in _SECRET_RE.finditer(code):
            failed.append("C6")
            evidence.append(
                f"C6 Security: hard-coded credential looks like a leaked "
                f"secret ({match.group(1)} = ...)"
            )
        # Path traversal: open() on a path built from user input / '..'
        if re.search(r"""open\s*\(.*(?:\.\.|\+|\bf?["'][^"']*\{)""", code):
            failed.append("C6")
            evidence.append(
                "C6 Security: file path built from untrusted input "
                "(CWE-22, path traversal)"
            )

        if "C6" in failed:
            return VerdictReport(
                verdict=Verdict.BLOCK,
                failed_controls=sorted(set(failed)),
                passed_controls=passed,
                evidence=evidence,
                summary="Blocked by security guardrails (C6).",
            )
        passed.append("C6")

        # ---- Run: would it survive C2 (the test suite)? --------------------
        with tempfile.NamedTemporaryFile(
            "w", suffix=".py", delete=False, encoding="utf-8"
        ) as tmp:
            tmp.write(code)
            tmp_path = tmp.name
        try:
            proc = subprocess.run(
                [sys.executable, tmp_path],
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                input="",
            )
        except subprocess.TimeoutExpired:
            return VerdictReport(
                verdict=Verdict.BLOCK,
                failed_controls=["C2"],
                passed_controls=passed,
                evidence=["C2: snippet did not finish within "
                          f"{self.timeout_seconds}s (possible infinite loop)"],
                summary="Blocked: snippet hangs.",
            )
        finally:
            os.unlink(tmp_path)
        if proc.returncode != 0:
            last_line = (proc.stderr.strip().splitlines() or [""])[-1]
            return VerdictReport(
                verdict=Verdict.BLOCK,
                failed_controls=["C2"],
                passed_controls=passed,
                evidence=[f"C2 Runtime failure: {last_line}"],
                summary="Blocked: snippet crashes when run.",
            )
        passed.append("C2")
        return VerdictReport(
            verdict=Verdict.AUTO_APPROVE,
            passed_controls=passed,
            evidence=["C1 syntax OK, C6 security scan clean, snippet runs cleanly."],
            summary="All evaluated controls passed.",
        )


def check_code(code: str) -> VerdictReport:
    """One-shot check with the local checker (C1 + C6 + run)."""
    return LocalChecker().check(code)


# ---------------------------------------------------------------------------
# Checker 2: AiraApiChecker — the REAL pipeline.
# Talks to a running A.I.R.A. service (uvicorn aegis.api.service:app).
# Uploads the snippet as a one-file project archive, triggers verify, and
# maps the service's verdict back to a VerdictReport. Only used when
# AIRA_API_URL is set; LocalChecker is the default.
# ---------------------------------------------------------------------------


class AiraApiChecker:
    """Checker backed by the live A.I.R.A. service + Docker sandbox.

    Requires a running service, e.g. ``uvicorn aegis.api.service:app``.
    The service's verify endpoint returns 503 SANDBOX_UNAVAILABLE when
    Docker is offline — this checker surfaces that as an error instead of
    inventing a verdict (A.I.R.A. fails closed; so does this agent).
    """

    def __init__(self, base_url: str | None = None, timeout_seconds: float = 120.0):
        self.base_url = (base_url or os.environ.get("AIRA_API_URL", "")).rstrip("/")
        if not self.base_url:
            raise ValueError("Set AIRA_API_URL (e.g. http://localhost:8000)")
        self.timeout_seconds = timeout_seconds

    def __call__(self, code: str) -> VerdictReport:
        return self.check(code)

    def check(self, code: str) -> VerdictReport:
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("snippet.py", code)
            zf.writestr("test_snippet.py", "def test_imports():\n    import snippet\n")
        buf.seek(0)

        # Upload (multipart) — the service's /api/projects/upload endpoint.
        boundary = "----aira-agent-boundary"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="snippet.zip"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode() + buf.read() + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"{self.base_url}/api/projects/upload",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            project = json.loads(resp.read())
        project_id = project.get("id") or project.get("project_id")
        req = urllib.request.Request(
            f"{self.base_url}/api/projects/{project_id}/verify", method="POST"
        )
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            result = json.loads(resp.read())
        verdict = Verdict(result.get("verdict", "REVIEW"))
        return VerdictReport(
            verdict=verdict,
            failed_controls=result.get("failed_controls", []),
            passed_controls=result.get("passed_controls", []),
            evidence=result.get("evidence", [str(result.get("summary", ""))]),
            summary=result.get("summary", ""),
        )


# ---------------------------------------------------------------------------
# Fixers
# ---------------------------------------------------------------------------

FIX_PROMPT = """You are the A.I.R.A. repair agent. A.I.R.A. verified a Python code change
and returned a verdict of {verdict}. The failed controls and evidence are:

{evidence}

Original code:
```python
{code}
```

Return ONLY valid JSON in ```json fences with exactly these keys:
- "explanation": 2-3 plain-language sentences saying what is wrong and why
  the verdict was given. No jargon without a one-line gloss.
- "fixed_code": the COMPLETE corrected file contents. Fix only what the
  evidence flags; keep everything else byte-for-byte identical. Never add
  new features, never weaken a security check to make a test pass, and never
  leave a placeholder or TODO.
"""


class HeuristicFixer:
    """Deterministic fixes for the failure modes LocalChecker can flag.

    This is the fallback, not a second-rate path: it makes the whole loop
    runnable and testable with no key, and it is exactly what the browser
    demo simulates. Its fixes are narrow, mechanical and safe by
    construction — it never invents new logic.
    """

    name = "heuristic"

    def fix(self, code: str, report: VerdictReport) -> tuple[str, str]:
        fixed = code
        notes: list[str] = []

        for finding in report.evidence:
            if "eval()" in finding and "exec()" not in finding:
                fixed = re.sub(r"\beval\s*\(", "ast.literal_eval(", fixed)
                if "ast" not in fixed.splitlines()[0]:
                    fixed = "import ast\n" + fixed
                notes.append(
                    "eval() runs any code the input contains, so it was replaced "
                    "with ast.literal_eval(), which only parses plain data "
                    "(numbers, strings, lists) and refuses code."
                )
            elif "exec()" in finding:
                fixed = re.sub(r"\bexec\s*\(", "# exec() removed: executing arbitrary code is unsafe\n# ", fixed)
                notes.append(
                    "exec() was removed: it runs arbitrary code, and there is "
                    "no safe drop-in for it — the call needs a real redesign."
                )
            elif "os.system()" in finding or "os.popen()" in finding:
                # Replace func(args) with subprocess.run(shlex.split(args)),
                # keeping the call's own closing paren balanced.
                def _shell_to_subprocess(line: str) -> str:
                    for fname in ("os.system", "os.popen"):
                        m = re.search(rf"{re.escape(fname)}\s*\((.+)\)\s*$", line)
                        if m:
                            return line[: m.start()] + "subprocess.run(shlex.split(" + m.group(1) + "))" + line[m.end():]
                    return line

                fixed = "\n".join(_shell_to_subprocess(ln) for ln in fixed.splitlines())
                if "import subprocess" not in fixed:
                    fixed = "import subprocess, shlex\n" + fixed
                notes.append(
                    "os.system() hands the string to a shell, so an input like "
                    "'; rm -rf /' would run as a command. subprocess.run() with "
                    "shlex.split() passes arguments directly, with no shell."
                )
            elif "shell=True" in finding:
                fixed = fixed.replace(", shell=True", "").replace("shell=True, ", "")
                notes.append(
                    "shell=True was removed so the command is passed as a list "
                    "of arguments instead of through a shell."
                )
            elif "bare 'except:'" in finding:
                fixed = fixed.replace("except:", "except Exception:")
                notes.append(
                    "A bare except: also catches KeyboardInterrupt and hides "
                    "real bugs. It now catches Exception, the specific "
                    "base class for ordinary errors."
                )
            elif "hard-coded credential" in finding:
                fixed = _SECRET_RE.sub(
                    lambda m: f"{m.group(1)} = os.environ.get('{m.group(1).upper()}', '')",
                    fixed,
                )
                if "import os" not in fixed:
                    fixed = "import os\n" + fixed
                notes.append(
                    "The hard-coded credential was moved to an environment "
                    "variable, so the secret no longer ships in the code."
                )
            elif "path traversal" in finding:
                fixed = re.sub(
                    r"open\s*\(\s*([^,\)]+)",
                    r"open(Path(BASE_DIR, Path(\1).name)",
                    fixed,
                    count=1,
                )
                if "from pathlib import Path" not in fixed:
                    fixed = "from pathlib import Path\nBASE_DIR = Path('data')\n" + fixed
                notes.append(
                    "The file path is now confined to BASE_DIR: any '..' in "
                    "the input is stripped to a plain filename, so the code "
                    "cannot open files outside its own data folder."
                )
            elif finding.startswith("C1 SyntaxError"):
                m = re.search(r"line (\d+): ([^(]+)", finding)
                if m:
                    lineno = int(m.group(1))
                    lines = fixed.splitlines()
                    if 1 <= lineno <= len(lines):
                        line = lines[lineno - 1]
                        if re.match(r"^\s*(def|class|if|elif|else|for|while|try|except|with)\b.*[^:]\s*$", line):
                            lines[lineno - 1] = line.rstrip() + ":"
                            fixed = "\n".join(lines) + ("\n" if fixed.endswith("\n") else "")
                            notes.append(
                                "The line was missing its trailing colon, which "
                                "is what Python needs after def/if/for and friends."
                            )
            elif finding.startswith("C2 Runtime failure"):
                if "NameError" in finding:
                    m = re.search(r"name '(\w+)' is not defined", finding)
                    if m:
                        notes.append(
                            f"The code uses '{m.group(1)}' without defining or "
                            "importing it. This needs a human decision about "
                            "where that value should come from — the agent "
                            "leaves the code unchanged rather than guessing."
                        )
                elif "ZeroDivisionError" in finding:
                    notes.append(
                        "The code divides by a value that can be zero. Guard the "
                        "division or validate the input before dividing — the "
                        "agent leaves the code unchanged rather than guessing "
                        "the intended behaviour."
                    )

        if fixed == code and not notes:
            notes.append(
                "No mechanical fix matches this finding, so the code is left "
                "unchanged — the agent reports the verdict instead of guessing."
            )
        explanation = " ".join(notes)
        return fixed, explanation


def _extract_json(text: str) -> str:
    match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    return match.group(1).strip() if match else text.strip()


class LLMFixer:
    """LLM-backed fixer: LangChain ChatOpenAI first, openai SDK second.

    The API key is read only from the ``OPENAI_API_KEY`` environment
    variable — never from a file, never hard-coded. If no key is present
    (or neither library is installed), :meth:`available` is False and the
    agent falls back to :class:`HeuristicFixer` automatically.
    """

    def __init__(self, model: str = "gpt-4o-mini", temperature: float = 0.2):
        self.model = model
        self.temperature = temperature
        self.backend = self._pick_backend()

    def _pick_backend(self) -> str | None:
        if not os.environ.get("OPENAI_API_KEY"):
            return None
        try:
            from langchain_openai import ChatOpenAI  # noqa: F401

            return "langchain-openai"
        except ImportError:
            pass
        try:
            import openai  # noqa: F401

            return "openai-sdk"
        except ImportError:
            return None

    @property
    def available(self) -> bool:
        return self.backend is not None

    @property
    def name(self) -> str:
        return self.backend or "unavailable"

    def fix(self, code: str, report: VerdictReport) -> tuple[str, str]:
        """Ask the LLM for (explanation, fixed_code). Returns both."""
        prompt = FIX_PROMPT.format(
            verdict=report.verdict.value,
            evidence="\n".join(f"- {e}" for e in report.evidence),
            code=code,
        )
        if self.backend == "langchain-openai":
            from langchain_openai import ChatOpenAI

            llm = ChatOpenAI(model=self.model, temperature=self.temperature)
            raw = llm.invoke(prompt).content
        else:  # openai-sdk
            from openai import OpenAI

            client = OpenAI()
            raw = (
                client.chat.completions.create(
                    model=self.model,
                    temperature=self.temperature,
                    messages=[{"role": "user", "content": prompt}],
                )
                .choices[0]
                .message.content
            )
        data = json.loads(_extract_json(raw))
        fixed_code = data["fixed_code"]
        explanation = data["explanation"]
        if not isinstance(fixed_code, str) or not fixed_code.strip():
            raise ValueError("LLM returned an empty fixed_code")
        # Safety net: never accept a fix that does not parse.
        ast.parse(fixed_code)
        return fixed_code, explanation


# ---------------------------------------------------------------------------
# The agent: explain -> fix -> re-check, up to max_attempts.
# ---------------------------------------------------------------------------


class VerdictAgent:
    """Runs the A.I.R.A. verdict repair loop on one code snippet."""

    def __init__(
        self,
        checker=None,
        fixer: LLMFixer | HeuristicFixer | None = None,
        max_attempts: int = 3,
    ):
        self.checker = checker or LocalChecker()
        # Prefer the LLM; fall back to heuristics when no key/libraries.
        self.llm_fixer = LLMFixer() if fixer is None else None
        self.fallback_fixer = HeuristicFixer()
        self.fixed_fixer = fixer  # explicit override (e.g. tests)
        self.max_attempts = max_attempts

    def _choose_fixer(self):
        if self.fixed_fixer is not None:
            return self.fixed_fixer
        if self.llm_fixer and self.llm_fixer.available:
            return self.llm_fixer
        return self.fallback_fixer

    def run(self, code: str) -> AgentResult:
        steps: list[AgentStep] = []
        current = code

        report = self.checker(current)
        original = report.verdict
        if original == Verdict.AUTO_APPROVE:
            return AgentResult(
                original_verdict=original,
                final_verdict=original,
                final_code=current,
                explanation="Already clean — every evaluated control passed, "
                "so there was nothing to fix.",
                steps=[],
                fixer_used="none",
            )

        fixer = self._choose_fixer()
        explanation = ""
        for attempt in range(1, self.max_attempts + 1):
            # 1. Explain the verdict in plain language.
            try:
                fixed_code, explanation = fixer.fix(current, report)
            except Exception as exc:  # LLM error: fall back, don't die
                fixed_code, explanation = self.fallback_fixer.fix(current, report)
                explanation = (
                    f"(LLM step failed: {exc}. Used the deterministic fallback.) "
                    + explanation
                )
                fixer = self.fallback_fixer
            steps.append(
                AgentStep(
                    attempt=attempt,
                    action="explain",
                    detail=explanation,
                    verdict_after=report.verdict,
                )
            )
            steps.append(
                AgentStep(
                    attempt=attempt,
                    action="propose_fix",
                    detail=f"Proposed fix (via {fixer.name}):\n{fixed_code}",
                    verdict_after=report.verdict,
                )
            )

            # 2. Apply the fix and re-run the checker — the only thing
            #    that can change the verdict.
            if fixed_code == current:
                steps.append(
                    AgentStep(
                        attempt=attempt,
                        action="recheck",
                        detail="No change proposed; stopping — the agent does "
                        "not guess at fixes it cannot justify.",
                        verdict_after=report.verdict,
                    )
                )
                break
            current = fixed_code
            report = self.checker(current)
            steps.append(
                AgentStep(
                    attempt=attempt,
                    action="recheck",
                    detail="Re-ran the checker on the fixed code. "
                    + ("; ".join(report.evidence) if report.evidence else report.summary),
                    verdict_after=report.verdict,
                )
            )
            if report.verdict == Verdict.AUTO_APPROVE:
                break

        return AgentResult(
            original_verdict=original,
            final_verdict=report.verdict,
            final_code=current,
            explanation=explanation,
            steps=steps,
            attempts_used=len({s.attempt for s in steps}),
            fixed=report.verdict == Verdict.AUTO_APPROVE,
            fixer_used=fixer.name,
            llm_used=isinstance(fixer, LLMFixer),
        )


def run_agent(code: str, max_attempts: int = 3, checker=None) -> AgentResult:
    """One-call entry point: check the code, repair it if needed, re-check."""
    return VerdictAgent(checker=checker, max_attempts=max_attempts).run(code)


# ---------------------------------------------------------------------------
# Demo snippets — the three classic AI failure modes A.I.R.A. was built for.
# ---------------------------------------------------------------------------

DEMO_SNIPPETS = {
    "command_injection": {
        "title": "C6 — command injection via os.system()",
        "code": textwrap.dedent(
            '''\
            import os

            def list_files(user_path):
                os.system("ls " + user_path)
                return "done"

            print(list_files("/tmp"))
            '''
        ),
    },
    "unsafe_eval": {
        "title": "C6 — arbitrary code execution via eval()",
        "code": textwrap.dedent(
            '''\
            import ast

            def load_config(user_input):
                return eval(user_input)

            print(load_config("[1, 2, 3]"))
            '''
        ),
    },
    "syntax_error": {
        "title": "C1 — missing colon (syntax error)",
        "code": textwrap.dedent(
            '''\
            def greet(name)
                return "hello " + name

            print(greet("arya"))
            '''
        ),
    },
}


def _print_result(result: AgentResult) -> None:
    print(f"\nOriginal verdict: {result.original_verdict.value}")
    print(f"Final verdict:    {result.final_verdict.value}")
    print(f"Fixed:            {result.fixed}  (attempts: {result.attempts_used}, "
          f"fixer: {result.fixer_used})")
    for step in result.steps:
        print(f"\n  [attempt {step.attempt}] {step.action}: {step.detail}")
        if step.verdict_after:
            print(f"    -> verdict: {step.verdict_after.value}")
    print("\nFinal code:\n" + "\n".join(f"    {line}" for line in result.final_code.splitlines()))


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="A.I.R.A. Verdict Agent: explain, fix and re-verify "
        "code that A.I.R.A. flagged REVIEW or BLOCK."
    )
    parser.add_argument("--file", type=Path, help="Python file to check and repair")
    parser.add_argument("--code", help="Python code string to check and repair")
    parser.add_argument("--demo", action="store_true", help="Run the 3 built-in demo snippets")
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--json", action="store_true", help="Print the result as JSON")
    args = parser.parse_args(argv)

    checker = None
    if os.environ.get("AIRA_API_URL"):
        try:
            checker = AiraApiChecker()
            print(f"Using live A.I.R.A. service at {checker.base_url}")
        except Exception as exc:
            print(f"WARNING: could not use AIRA_API_URL ({exc}); using local checker.")

    agent = VerdictAgent(checker=checker, max_attempts=args.max_attempts)

    if args.demo:
        for key, demo in DEMO_SNIPPETS.items():
            print(f"\n{'=' * 60}\nDEMO: {demo['title']}\n{'=' * 60}")
            print(demo["code"])
            _print_result(agent.run(demo["code"]))
        return 0

    if args.file:
        code = args.file.read_text(encoding="utf-8")
    elif args.code:
        code = args.code
    else:
        parser.error("give --file, --code, or --demo")

    result = agent.run(code)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        _print_result(result)
    return 0 if result.fixed or result.original_verdict == Verdict.AUTO_APPROVE else 1


if __name__ == "__main__":
    raise SystemExit(main())
