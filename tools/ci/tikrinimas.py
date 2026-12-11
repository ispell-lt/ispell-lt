#!/usr/bin/env python3
"""Žodyno failų patikra CI darbui: koduotė, žymės, dublikatai ir kontroliniai žodžiai."""

import argparse, collections, os, re, subprocess, sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


DICTS = ["lietuviu." + x for x in "zodziai jargon vardai veiksmazodziai ivpk ivairus".split()]


HERE = os.path.dirname(os.path.abspath(__file__))


LETTERS = "aąbcčdeęėfghiįyjklmnoprsštuųūvzž"


# Raidės q, w, x pasitaiko tik svetimuose terminuose, varduose ir vienetuose, todėl leidžiamos tik tų failų įrašuose.
FOREIGN_OK = {"lietuviu.jargon", "lietuviu.ivairus", "lietuviu.vardai"}


OK_CHARS = set(LETTERS + LETTERS.upper())


OK_FOREIGN = OK_CHARS | set("qwxQWX")


def run(cmd, inp=None, cwd=ROOT, env=None):
    return subprocess.run(cmd, input=inp, capture_output=True, text=True, cwd=cwd, check=True, env=env).stdout


def decode(b):
    # Senesnės versijos saugojo failus ISO-8859-13 koduote.
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("iso8859-13")


def git_show(ref, path):
    p = subprocess.run(["git", "show", f"{ref}:{path}"], capture_output=True, cwd=ROOT)
    return decode(p.stdout) if p.returncode == 0 else None


def resolve_base(ref):
    if valid_ref(ref):
        return ref
    # Po force push senojo commit'o klone nėra, bet GitHub jį dažnai dar atiduoda pagal SHA.
    if ref and re.fullmatch(r"[0-9a-f]{40}", ref) and set(ref) != {"0"}:
        subprocess.run(["git", "fetch", "-q", "origin", ref], capture_output=True, cwd=ROOT)
        if valid_ref(ref):
            return ref
    # Pirmas šakos push neturi bazės, todėl imame atšakojimo tašką nuo master.
    for m in ("origin/master", "master"):
        if valid_ref(m):
            p = subprocess.run(["git", "merge-base", "HEAD", m], capture_output=True, text=True, cwd=ROOT)
            mb = p.stdout.strip() if p.returncode == 0 else ""
            head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=ROOT).stdout.strip()
            if mb and mb != head:
                return mb
            # Pačiame master (pvz., po force push) atšakojimo taškas yra HEAD, o su juo patikra nieko nerastų.
            if mb == head and valid_ref("HEAD~1"):
                print("Įspėjimas: bazė nerasta, todėl tikrinamas tik paskutinis commit'as.")
                return "HEAD~1"
            return None
    return None


def build_head():
    run(["make", "myspell"])
    return os.path.join(ROOT, "build", "myspell", "lt_LT")


def valid_ref(ref):
    return bool(ref) and not set(ref) <= {"0"} and subprocess.run(
        ["git", "rev-parse", "--verify", "-q", ref + "^{commit}"], capture_output=True, cwd=ROOT).returncode == 0


def aff_flags(text):
    return set(re.findall(r"^\s*flag\s+\*?(\S):", text, re.M))


def problems(name, raw, flags):
    # Raktas be eilutės numerio, kad su baze lygintume pačias problemas, ne jų vietą.
    out, seen = [], collections.Counter()
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    except UnicodeDecodeError as e:
        return [((name, "koduotė", ""), f"{name}: ne UTF-8 ({e})")]
    for i, line in enumerate(text.split("\n"), 1):
        where = f"{name}:{i}"
        if "\r" in line:
            out.append(((name, "CR", line.strip()), f"{where}: eilutės pabaigoje CR"))
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        e = parts[0]
        if len(parts) > 1 and not parts[1].startswith("#"):
            out.append(((name, "šiukšlės", s), f"{where}: po įrašo ne komentaras: {s}"))
        w, _, fl = e.partition("/")
        bad = sorted(set(c for c in fl if c not in flags))
        if bad:
            out.append(((name, "žymė", e), f"{where}: nežinoma žymė {''.join(bad)}: {e}"))
        ok = OK_FOREIGN if name in FOREIGN_OK else OK_CHARS
        odd = sorted(set(c for c in w if c not in ok))
        if odd:
            out.append(((name, "simbolis", e), f"{where}: neleistinas simbolis {''.join(odd)!r}: {e}"))
        seen[e] += 1
        if seen[e] == 2:
            out.append(((name, "dublikatas", e), f"{where}: įrašas kartojasi: {e}"))
    return out


def hunspell_list(dic, words):
    # -l grąžina žodžius, kurių žodynas nepriima.
    words = list(words)
    if not words:
        return set()
    return set(run(["hunspell", "-i", "UTF-8", "-d", dic, "-l"], "\n".join(words) + "\n").split()) & set(words)


def cmd_files(a):
    aff = open(os.path.join(ROOT, "lietuviu.aff"), encoding="utf-8").read()
    flags = aff_flags(aff)
    now = []
    for d in DICTS:
        now += problems(d, open(os.path.join(ROOT, d), "rb").read(), flags)
    old = set()
    base = resolve_base(a.base)
    if base:
        bflags = aff_flags(git_show(base, "lietuviu.aff") or "")
        for d in DICTS:
            # Bazės failą duodame baitais, kad ir ten būtų užfiksuota koduotės problema, jei ji jau buvo.
            p = subprocess.run(["git", "show", f"{base}:{d}"], capture_output=True, cwd=ROOT)
            if p.returncode == 0:
                old |= {k for k, _ in problems(d, p.stdout, bflags)}
                old |= {k for k, _ in problems(d, decode(p.stdout), bflags)}
    # Be bazės dublikatai tik įspėjimai, bet sugadinti įrašai visada klaida.
    new = [m for k, m in now if k not in old] if base else [m for k, m in now if k[1] != "dublikatas"]
    kept = len(now) - len(new)
    errors = list(new)
    # Žodyną surenkame po failų patikros, kad sugadintas failas būtų parodytas net tada, kai surinkimas nepavyksta.
    try:
        dic = build_head()
    except subprocess.CalledProcessError as e:
        dic = None
        errors.append("make myspell nepavyko: " + ((e.stderr or "") + (e.stdout or ""))[-500:].strip())
    if dic:
        good = [w for w in open(os.path.join(HERE, "teisingi.txt"), encoding="utf-8").read().split() if w]
        bad = [w for w in open(os.path.join(HERE, "klaidingi.txt"), encoding="utf-8").read().split() if w]
        rej = hunspell_list(dic, good)
        errors += [f"teisingas žodis atmestas: {w}" for w in good if w in rej]
        rej = hunspell_list(dic, bad)
        errors += [f"klaida priimta: {w}" for w in bad if w not in rej]
    print(f"Senų problemų (jau buvo bazėje): {kept}" if base else f"Problemų failuose: {len(now)} (bazės nėra, todėl jos tik įspėjimai)")
    if not base:
        for k, m in now[:50]:
            if k[1] == "dublikatas":
                print("  įspėjimas:", m)
    for m in errors:
        print("KLAIDA:", m)
    print("Gerai" if not errors else f"Klaidų: {len(errors)}")
    return 1 if errors else 0


def main():
    p = argparse.ArgumentParser(description=__doc__)
    s = p.add_subparsers(dest="cmd", required=True)
    f = s.add_parser("failai", help="patikrina žodyno failus ir kontrolinius žodžius")
    f.add_argument("--baze", dest="base", default="", help="bazinė versija; klaida tik dėl naujų problemų")
    a = p.parse_args()
    sys.exit(cmd_files(a))


if __name__ == "__main__":
    main()
