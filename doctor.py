"""
doctor.py
---------
Run this from the insightiq folder when something will not start:

    python doctor.py

It checks each link in the chain and stops at the first real problem,
telling you exactly what to fix.
"""

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ok, fail, warn = "  [ok]  ", "  [FAIL]", "  [warn]"


def main() -> int:
    print(f"\nInsightIQ doctor\nfolder: {HERE}\n" + "-" * 58)
    problems = []

    # ---- 1. are we in the right folder ----
    print("\n1. Project layout")
    for f in ("app.py", "config.py", "core/spec.py", "agents/planner.py",
              "translate/to_sql.py", "templates/index.html"):
        if (HERE / f).exists():
            print(ok, f)
        else:
            print(fail, f, "is missing")
            problems.append(f"{f} is missing. Check the folder structure.")

    for pkg in ("core", "agents", "translate", "viz"):
        init = HERE / pkg / "__init__.py"
        if init.exists():
            print(ok, f"{pkg}/__init__.py")
        else:
            print(fail, f"{pkg}/__init__.py is missing")
            problems.append(
                f"Create an empty file at {pkg}/__init__.py, "
                f"otherwise Python cannot import that package."
            )

    # ---- 2. packages ----
    print("\n2. Installed packages")
    for mod, hint in (("flask", "pip install Flask"),
                      ("pandas", "pip install pandas"),
                      ("groq", "pip install groq"),
                      ("dotenv", "pip install python-dotenv"),
                      ("openpyxl", "pip install openpyxl"),
                      ("sqlglot", "pip install sqlglot (optional)")):
        try:
            __import__(mod)
            print(ok, mod)
        except ImportError:
            level = warn if mod in ("sqlglot", "openpyxl") else fail
            print(level, f"{mod} not installed  ->  {hint}")
            if level == fail:
                problems.append(f"{mod} is not installed. Run: {hint}")

    # ---- 3. the .env file ----
    print("\n3. Environment file")
    env = HERE / ".env"
    stray = [p.name for p in HERE.glob(".env*") if p.name != ".env"
             and p.name != ".env.example"]

    if env.exists():
        print(ok, ".env found")
        raw = env.read_text(encoding="utf-8", errors="replace")
        if raw.startswith("\ufeff"):
            print(warn, "file starts with a BOM, save it as plain UTF-8")
        for line in raw.splitlines():
            if line.strip().startswith("GROQ_API_KEY"):
                value = line.split("=", 1)[-1].strip()
                if value.startswith(("'", '"')):
                    print(fail, "the key is wrapped in quotes, remove them")
                    problems.append(
                        'Write GROQ_API_KEY=gsk_xxx with no quotes around the value.'
                    )
                elif not value:
                    print(fail, "GROQ_API_KEY line is empty")
                    problems.append("Put your actual key after GROQ_API_KEY=")
                else:
                    print(ok, f"GROQ_API_KEY line present, {len(value)} characters")
                break
        else:
            print(fail, "no GROQ_API_KEY line in .env")
            problems.append("Add a line: GROQ_API_KEY=gsk_your_key_here")
    else:
        print(fail, ".env not found next to app.py")
        if stray:
            print(fail, f"but these look close: {', '.join(stray)}")
            problems.append(
                f"Rename {stray[0]} to .env  ->  Rename-Item {stray[0]} .env\n"
                "     Notepad silently adds .txt, which is the usual cause."
            )
        else:
            problems.append("Create a .env file next to app.py with GROQ_API_KEY=...")

    # ---- 4. does config actually see the key ----
    print("\n4. Key visible to the app")
    sys.path.insert(0, str(HERE))
    try:
        import config
        key = config.GROQ_API_KEY
        if key:
            print(ok, f"config.GROQ_API_KEY loaded, {len(key)} characters, "
                      f"starts with {key[:4]}")
            if not key.startswith("gsk_"):
                print(warn, "Groq keys normally start with gsk_")
        else:
            print(fail, "config.GROQ_API_KEY is empty")
            if os.getenv("GROQ_API_KEY"):
                print(warn, "the shell has the variable but config did not pick it up")
            problems.append(
                "The key is not reaching config.py. Either python-dotenv is not "
                "installed, or .env sits in a different folder than app.py."
            )
    except Exception as exc:
        print(fail, f"could not import config: {exc}")
        problems.append(f"config.py failed to import: {exc}")
        key = ""

    # ---- 5. live call ----
    print("\n5. Live call to Groq")
    if not key:
        print(warn, "skipped, no key")
    else:
        try:
            from groq import Groq
            client = Groq(api_key=key)
            resp = client.chat.completions.create(
                model=config.LLM_MODEL,
                messages=[{"role": "user", "content": "Reply with the word ok."}],
                max_tokens=5,
                timeout=20,
            )
            print(ok, f"model {config.LLM_MODEL} replied: "
                      f"{resp.choices[0].message.content.strip()!r}")
        except Exception as exc:
            text = str(exc)
            print(fail, text[:200])
            if "401" in text or "invalid_api_key" in text or "Invalid API Key" in text:
                problems.append(
                    "Groq rejected the key. Generate a fresh one at "
                    "console.groq.com/keys and paste it again."
                )
            elif "model" in text.lower() and "not found" in text.lower():
                problems.append(
                    f"The model {config.LLM_MODEL} is not available on your account. "
                    "Try LLM_MODEL=llama-3.1-8b-instant in .env."
                )
            elif "connect" in text.lower() or "timeout" in text.lower():
                problems.append(
                    "Could not reach Groq. Check your internet, VPN or company proxy."
                )
            else:
                problems.append(f"Groq call failed: {text[:160]}")

    # ---- verdict ----
    print("\n" + "-" * 58)
    if not problems:
        print("Everything checks out. Start the app with: python app.py\n")
        return 0

    print(f"{len(problems)} thing(s) to fix:\n")
    for i, p in enumerate(problems, 1):
        print(f"  {i}. {p}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())