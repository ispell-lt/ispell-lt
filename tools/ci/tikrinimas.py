#!/usr/bin/env python3
"""Žodyno patikros CI darbui: failai (šaltinių patikra) ir pakeitimai (formų ataskaita)."""

import argparse
import collections
import concurrent.futures
import csv
import glob
import gzip
import hashlib
import io
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
from decimal import Decimal

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


DICTS = ["lietuviu." + x for x in ["zodziai", "jargon", "vardai", "veiksmazodziai", "ivpk", "ivairus"]]


def makefile_dicts(root, fallback):
    # Žodyno failų sąrašas yra Makefile kintamasis DICTS, todėl naujas failas (pvz., lietuviu.teise) pastebimas be įrankio pakeitimo.
    try:
        with open(os.path.join(root, "Makefile"), encoding="utf-8") as f:
            text = f.read().replace("\\\n", " ")
    except OSError:
        return fallback
    found = []
    for m in re.finditer(r"^DICTS\s*(\+=|:?=)(.*)$", text, re.MULTILINE):
        # Priskyrimas pradeda sąrašą iš naujo, o += prideda, kaip daro make.
        found = (found if m.group(1) == "+=" else []) + m.group(2).split()
    # Sąrašą lemia Makefile, o ištrinto failo pavadinimas praleidžiamas, kad patikra nelūžtų dėl jo išbraukimo.
    found = [d for d in found if os.path.exists(os.path.join(root, d))]
    return found or fallback


DICTS = makefile_dicts(ROOT, DICTS)

HERE = os.path.dirname(os.path.abspath(__file__))


LETTERS = "aąbcčdeęėfghiįyjklmnoprsštuųūvzž"


# Raidės q, w, x pasitaiko tik svetimuose terminuose, varduose ir vienetuose, todėl leidžiamos tik tų failų įrašuose.
FOREIGN_OK = {"lietuviu.jargon", "lietuviu.ivairus", "lietuviu.vardai"}


OK_CHARS = set(LETTERS + LETTERS.upper())


OK_FOREIGN = OK_CHARS | set("qwxQWX")
ALPHABET = "aąbcčdeęėfghiįyjklmnoprsštuųūvzž"


def run(cmd, inp=None, cwd=ROOT, env=None):
    return subprocess.run(cmd, input=inp, capture_output=True, text=True, cwd=cwd, check=True, env=env).stdout


def dic_roots(path):
    with open(path, "rb") as f:
        return sum(1 for _ in f) - 1


def hunspell_mem(dic):
    # Atskiras Python procesas, nes RUSAGE_CHILDREN rodo didžiausią visų baigtų vaikų atmintį, o reikia tik šio Hunspell.
    code = ("import resource, subprocess, sys; subprocess.run(sys.argv[1:], input=b'', capture_output=True); "
            "print(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)")
    # Vienas matavimas svyruoja ±0,2 MB, todėl imame mažiausią iš trijų.
    out = []
    for _ in range(3):
        try:
            out.append(int(run([sys.executable, "-c", code, "hunspell", "-i", "UTF-8", "-d", dic, "-l"]).split()[0]) * 1024)
        except (subprocess.CalledProcessError, ValueError, IndexError):
            pass
    return min(out) if out else None


def decode(b):
    # Senesnės versijos saugojo failus ISO-8859-13 koduote.
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("iso8859-13")


def git_show(ref, path):
    p = subprocess.run(["git", "show", f"{ref}:{path}"], capture_output=True, check=False, cwd=ROOT)
    return decode(p.stdout) if p.returncode == 0 else None


def resolve_base(ref):
    if valid_ref(ref):
        return ref
    # Po force push senojo commit'o klone nėra, bet GitHub jį dažnai dar atiduoda pagal SHA.
    if ref and re.fullmatch(r"[0-9a-f]{40}", ref) and set(ref) != {"0"}:
        subprocess.run(["git", "fetch", "-q", "origin", ref], capture_output=True, check=False, cwd=ROOT)
        if valid_ref(ref):
            return ref
    # Pirmas šakos push neturi bazės, todėl imame atšakojimo tašką nuo master.
    for m in ("origin/master", "master"):
        if valid_ref(m):
            p = subprocess.run(["git", "merge-base", "HEAD", m], capture_output=True, text=True, check=False, cwd=ROOT)
            mb = p.stdout.strip() if p.returncode == 0 else ""
            head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False, cwd=ROOT).stdout.strip()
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


def read_file(p, mode="r"):
    # Failą skaitome per with, kad jis būtų uždarytas iškart, o ne tik šiukšlių surinkėjui.
    with open(p, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as f:
        return f.read()


def write_file(p, s):
    with open(p, "w", encoding="utf-8") as f:
        f.write(s)


def valid_ref(ref):
    return bool(ref) and not set(ref) <= {"0"} and subprocess.run(
        ["git", "rev-parse", "--verify", "-q", ref + "^{commit}"], capture_output=True, check=False, cwd=ROOT).returncode == 0


def aff_flags(text):
    return set(re.findall(r"^\s*flag\s+\*?(\S):", text, re.MULTILINE))


def aff_rules(aff, conf):
    # Sąlygas imame iš myspell formos, nes ją sukuria tas pats konverteris, kurį naudoja make myspell.
    with tempfile.TemporaryDirectory() as d:
        pa, pc = os.path.join(d, "a.aff"), os.path.join(d, "c.aff")
        write_file(pa, aff)
        write_file(pc, conf)
        # Laikiną failą rašome UTF-8, todėl -d nurodo tai net tada, kai senos bazės antraštėje parašyta ISO-8859-13.
        p = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "ispell2myspell.py"), "-c", pc, "-d", "UTF-8", "-e", "UTF-8", "-s", pa],
                           capture_output=True, check=False, cwd=ROOT)
    if p.returncode != 0:
        return None
    rules = collections.defaultdict(list)
    for line in p.stdout.decode("utf-8", "replace").split("\n"):
        f = line.split()
        if len(f) >= 5 and f[0] in ("SFX", "PFX"):
            strip = "" if f[2] == "0" else f[2]
            cond = None if f[4] == "." else cond_re(f[4], f[0] == "SFX")
            rules[f[1]].append((f[0] == "SFX", strip, cond))
    return rules


def cond_re(cond, sfx):
    # Hunspell sąlyga nėra reguliarioji išraiška: ji turi tik raides, taškus ir [ ] arba [^ ] grupes, todėl kitus simbolius ekranuojame.
    out, i = [], 0
    while i < len(cond):
        c = cond[i]
        if c == "[":
            j = cond.find("]", i + 1)
            if j < 0:
                return None
            body = cond[i + 1:j]
            neg = body.startswith("^")
            out.append("[" + ("^" if neg else "") + "".join(re.escape(x) for x in body[neg:]) + "]")
            i = j + 1
            continue
        out.append("." if c == "." else re.escape(c))
        i += 1
    # Neatpažintą sąlygą laikome tinkančia, kad patikra nekeltų klaidingų klaidų.
    try:
        return re.compile("".join(out) + "$" if sfx else "^" + "".join(out))
    except re.error:
        return None


def fits(w, rules):
    # Žymė tinka, jei bent viena jos taisyklė gali būti pritaikyta žodžiui; kitaip ji nesukuria nė vienos formos.
    for sfx, strip, cond in rules:
        if strip and not (w.endswith(strip) if sfx else w.startswith(strip)):
            continue
        if cond is None or cond.search(w):
            return True
    return False


def problems(name, raw, flags, rules=None):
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
        bad = sorted({c for c in fl if c not in flags})
        if bad:
            out.append(((name, "žymė", e), f"{where}: nežinoma žymė {''.join(bad)}: {e}"))
        unfit = sorted({c for c in fl if rules and c in rules and not fits(w, rules[c])})
        if unfit:
            out.append(((name, "netinka", e), f"{where}: žymė {''.join(unfit)} netinka žodžiui (nesukuria formų): {e}"))
        ok = OK_FOREIGN if name in FOREIGN_OK else OK_CHARS
        odd = sorted({c for c in w if c not in ok})
        if odd:
            out.append(((name, "simbolis", e), f"{where}: neleistinas simbolis {''.join(odd)!r}: {e}"))
        seen[e] += 1
        if seen[e] == 2:
            out.append(((name, "dublikatas", e), f"{where}: įrašas kartojasi: {e}"))
    return out


HCACHE = {"dir": None, "dics": set(), "mem": {}, "lock": threading.Lock()}
# Viena Hunspell dalis turi būti pakankamai didelė, kad žodyno įkėlimas (0,1 s) būtų nereikšmingas.
HUNSPELL_CHUNK = 20000


def hunspell_raw(dic, words):
    # -l grąžina žodžius, kurių žodynas nepriima; Hunspell naudoja vieną branduolį, todėl formas dalijame kelioms programoms.
    n = min(os.cpu_count() or 1, math.ceil(len(words) / HUNSPELL_CHUNK))
    if n <= 1:
        return set(run(["hunspell", "-i", "UTF-8", "-d", dic, "-l"], "\n".join(words) + "\n").split())
    parts = [words[i::n] for i in range(n)]
    with concurrent.futures.ThreadPoolExecutor(n) as ex:
        outs = ex.map(lambda p: run(["hunspell", "-i", "UTF-8", "-d", dic, "-l"], "\n".join(p) + "\n"), parts)
        return {w for o in outs for w in o.split()}


def dic_key(dic):
    h = hashlib.sha256()
    for ext in (".dic", ".aff"):
        with open(dic + ext, "rb") as f:
            h.update(f.read())
    return h.hexdigest()[:16]


def hunspell_cache(dic):
    # Prisegto žodyno atsakymas formai nesikeičia, todėl jį laikome podėlyje; kiekvienas procesas rašo savo failą, kad lygiagretūs paleidimai nesimaišytų.
    with HCACHE["lock"]:
        if dic in HCACHE["mem"]:
            return HCACHE["mem"][dic]
        key = dic_key(dic)
        mem = {}
        for p in glob.glob(os.path.join(HCACHE["dir"], f"hunspell-{key}-*.tsv")):
            with open(p, encoding="utf-8") as f:
                for line in f:
                    w, _, r = line.rstrip("\n").rpartition("\t")
                    if w:
                        mem[w] = r == "1"
        HCACHE["mem"][dic] = (mem, os.path.join(HCACHE["dir"], f"hunspell-{key}-{os.getpid()}.tsv"), threading.Lock())
        return HCACHE["mem"][dic]


def hunspell_prune(d, dics):
    # Senų žodynų versijų atsakymai nebereikalingi, o vieno žodyno failai sujungiami, kad podėlis neaugtų be ribų.
    keep = {dic_key(x) for x in dics}
    for p in glob.glob(os.path.join(d, "hunspell-*-*.tsv")):
        if os.path.basename(p).split("-")[1] not in keep:
            os.remove(p)
    for k in keep:
        ps = sorted(glob.glob(os.path.join(d, f"hunspell-{k}-*.tsv")))
        if len(ps) > 8:
            out = os.path.join(d, f"hunspell-{k}-0.tsv.tmp")
            with open(out, "w", encoding="utf-8") as g:
                for p in ps:
                    with open(p, encoding="utf-8") as f:
                        shutil.copyfileobj(f, g)
            for p in ps:
                os.remove(p)
            os.replace(out, out[:-4])


def hunspell_list(dic, words):
    words = list(dict.fromkeys(words))
    if not words:
        return set()
    if not HCACHE["dir"] or dic not in HCACHE["dics"]:
        return hunspell_raw(dic, words) & set(words)
    mem, path, lock = hunspell_cache(dic)
    todo = [w for w in words if w not in mem]
    if todo:
        rej = hunspell_raw(dic, todo)
        with lock:
            with open(path, "a", encoding="utf-8") as f:
                f.write("".join(f"{w}\t{1 if w in rej else 0}\n" for w in todo))
            mem.update((w, w in rej) for w in todo)
    return {w for w in words if mem[w]}


def cmd_files(a):
    aff = read_file(os.path.join(ROOT, "lietuviu.aff"))
    conf = read_file(os.path.join(ROOT, "etc", "myspell", "myspell.aff"))
    flags = aff_flags(aff)
    rules = aff_rules(aff, conf)
    now = []
    for d in DICTS:
        now += problems(d, read_file(os.path.join(ROOT, d), "rb"), flags, rules)
    old, brules = set(), None
    base = resolve_base(a.base)
    if base:
        baff = git_show(base, "lietuviu.aff") or ""
        bflags = aff_flags(baff)
        brules = aff_rules(baff, git_show(base, "etc/myspell/myspell.aff") or conf) if baff else None
        for d in DICTS:
            # Bazės failą duodame baitais, kad ir ten būtų užfiksuota koduotės problema, jei ji jau buvo.
            p = subprocess.run(["git", "show", f"{base}:{d}"], capture_output=True, check=False, cwd=ROOT)
            if p.returncode == 0:
                old |= {k for k, _ in problems(d, p.stdout, bflags, brules)}
                old |= {k for k, _ in problems(d, decode(p.stdout), bflags, brules)}
    # Be bazės dublikatai tik įspėjimai; be bazės taisyklių nežinome, kurie netinkami įrašai jau buvo, todėl ir jie tik įspėjimai.
    soft = set() if base else {"dublikatas"}
    if not base or brules is None:
        soft.add("netinka")
    fresh = [(k, m) for k, m in now if not base or k not in old]
    errors = [m for k, m in fresh if k[1] not in soft]
    warnings = [m for k, m in fresh if k[1] in soft]
    kept = len(now) - len(fresh)
    if rules is None:
        warnings.insert(0, "žymių tinkamumo patikra nepaleista, nes ispell2myspell.py nepavyko")
    # Žodyną surenkame po failų patikros, kad sugadintas failas būtų parodytas net tada, kai surinkimas nepavyksta.
    try:
        dic = build_head()
    except subprocess.CalledProcessError as e:
        dic = None
        errors.append("make myspell nepavyko: " + ((e.stderr or "") + (e.stdout or ""))[-500:].strip())
    if dic:
        good = [w for w in read_file(os.path.join(HERE, "teisingi.txt")).split() if w]
        bad = [w for w in read_file(os.path.join(HERE, "klaidingi.txt")).split() if w]
        rej = hunspell_list(dic, good)
        errors += [f"teisingas žodis atmestas: {w}" for w in good if w in rej]
        rej = hunspell_list(dic, bad)
        errors += [f"klaida priimta: {w}" for w in bad if w not in rej]
    print(f"Senų problemų (jau buvo bazėje): {kept}" if base else f"Problemų failuose: {len(now)} (bazės nėra, todėl jos tik įspėjimai)")
    for m in warnings[:50]:
        print("  įspėjimas:", m)
    for m in errors:
        print("KLAIDA:", m)
    print("Gerai" if not errors else f"Klaidų: {len(errors)}")
    return 1 if errors else 0


def build_base(ref, tmp):
    wt = os.path.join(tmp, "bazė")
    run(["git", "worktree", "add", "--detach", wt, ref])
    run(["make", "myspell"], cwd=wt)
    to_utf8(os.path.join(wt, "build", "myspell", "lt_LT"))
    return wt


def to_utf8(prefix):
    # Senesnis master kūrė ISO-8859-13 žodyną be SET eilutės, todėl jį perrašome į UTF-8.
    aff = read_file(prefix + ".aff", "rb")
    if re.search(rb"^SET\s+UTF-8", aff, re.MULTILINE):
        return
    text = re.sub(r"^SET\s+\S+\n", "", decode(aff), flags=re.MULTILINE)
    write_file(prefix + ".aff", "SET UTF-8\n" + text)
    write_file(prefix + ".dic", decode(read_file(prefix + ".dic", "rb")))


def forms(dic_prefix, out, cache=None):
    key = None
    if cache:
        # Tas pats žodynas duoda tas pačias formas, todėl vietiniai paleidimai jas ima iš podėlio pagal .dic ir .aff maišą.
        h = hashlib.sha256()
        for ext in (".dic", ".aff"):
            with open(dic_prefix + ext, "rb") as f:
                h.update(f.read())
        key = os.path.join(cache, h.hexdigest()[:16] + ".txt")
        if os.path.exists(key):
            os.utime(key)
            return key
        os.makedirs(cache, exist_ok=True)
        out = key + f".{os.getpid()}.tmp"
    # Įspėjimai eina į failą, nes neskaitomas vamzdis sustabdytų unmunch.
    with open(out, "w", encoding="utf-8") as f, tempfile.TemporaryFile() as e:
        p1 = subprocess.Popen(["unmunch", dic_prefix + ".dic", dic_prefix + ".aff"], stdout=subprocess.PIPE, stderr=e)
        subprocess.run(["sort", "-u"], stdin=p1.stdout, stdout=f, env=dict(os.environ, LC_ALL="C"), check=True)
        p1.stdout.close()
        rc = p1.wait()
        e.seek(0)
        err = e.read().decode("utf-8", "replace")
        if rc != 0:
            if key:
                os.remove(out)
            raise RuntimeError(f"unmunch {dic_prefix} nepavyko: {err[-500:]}")
    if key:
        os.replace(out, key)
        # Vienas formų failas užima apie 500 MB, todėl podėlyje laikome tik naujausius.
        old = sorted((p for p in os.listdir(cache) if p.endswith(".txt")), key=lambda p: os.path.getmtime(os.path.join(cache, p)))
        for p in old[:-CACHE_KEEP]:
            os.remove(os.path.join(cache, p))
        return key
    return out


CACHE_KEEP = 3
# Virš šios ribos Semantika, DLKŽ6 ir šaknų paieška tikrina tik BLKT formas ir imtį, nes viena patikra trunka apie 15 min. milijonui formų.
BIG_CHANGE = 1000000
CHECK_SAMPLE = 50000


def comm_both(a, b):
    # Vienas comm perskaito abu didelius failus vieną kartą: be tabuliacijos eilutė yra tik a, su ja – tik b.
    new, lost = [], []
    for line in run(["comm", "-3", a, b], env=dict(os.environ, LC_ALL="C")).split("\n"):
        w, out = (line[1:], new) if line.startswith("\t") else (line, lost)
        # Eilutės su tarpais nėra viena forma, o hunspell -l jas skaidytų į dalis.
        if w and not any(c.isspace() for c in w):
            out.append(w)
    return new, lost


def stems(dic, words):
    res = collections.defaultdict(set)
    for line in run(["hunspell", "-d", dic, "-s"], "\n".join(words) + "\n").splitlines():
        p = line.split()
        if len(p) >= 2:
            res[p[0]].add(p[1])
    return res


TYPES = ["zin", "dok", "neg", "sak", "gro"]
TYPE_NAMES = {"zin": "žiniasklaida", "dok": "dokumentai", "neg": "negrožinė", "sak": "sakytinė", "gro": "grožinė"}
# Teisės ir kanceliarijos tekstai turi savo žodyną, todėl bazinio žodyno dažnis skaičiuojamas be jų (docs/kriterijai-issue.md).
GENERAL = [i for i, t in enumerate(TYPES) if t != "dok"]
DOK = TYPES.index("dok")
# Taisyklė: kiekvienas tekstynu paremtas sprendimas skaito visus tekstynus (BLKT, knygas, DLKT, MATAS, LKI, KLASIUS), ne vien BLKT.
# Dažnumo ribos pavartojimais milijonui bendrinės kalbos žodžių, kaip kriterijuose.
PPM_FREQUENT, PPM_USED, PPM_RARE = 1.0, 0.1, 0.01
# Tekstų rūšis laikoma šaltiniu, kai įrašo formos joje pasitaiko bent tiek kartų.
SOURCE_MIN = 10
# Maži tekstynai (MATAS, KLASIUS, LKI) turi < 2 mln. žodžių, todėl juose užtenka dviejų pavartojimų.
SMALL_MIN = 2
def spaced(n):
    # Tūkstančius skiriame tarpais, kaip ir dydžio lentelėje.
    return f"{n:,}".replace(",", " ")


def fppm(x, n=3):
    # Laipsnio rodiklis (1,13e+03) skaitytojui neaiškus, todėl skaičių rašome be jo, o tūkstančius skiriame tarpais.
    s = format(Decimal(f"{x:.{n}g}"), "f")
    i, _, f = s.partition(".")
    # Ataskaita lietuviška, todėl dešimtainis skyriklis yra kablelis.
    return spaced(int(i)) if abs(x) >= 1000 else (i + "," + f if f else i)


def kiek(n, one, few, many):
    # Lietuvių kalboje daiktavardžio forma po skaičiaus priklauso nuo paskutinių skaitmenų.
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 9 and not 12 <= n % 100 <= 19 else many


STRIP = str.maketrans("ąčęėįšųūž", "aceeisuuz")


YEARS = list(range(1990, 2027))
RECENT = 5
YEAR_MIN_WORDS = 10_000_000
# Metų dažniai ir tekstų skaičiai reikalingoms formoms ir visų formų metų sumos; juos užpildo tik ci-formos lentelė.
BLKT_YEARS, YEAR_TOTALS = {}, []


BLKT_META = {}


KNYGOS, KNYGOS_TOT = {}, {}
# BLKT tekstų skaičius (derived/dokumentai.parquet, revizija 18dc052); CI jo neatsisiunčia, todėl jis įrašytas čia.
BLKT_DOCS = 8438155
# Bendrinės kalbos ir teisės bei kanceliarijos BLKT tekstų skaičiai (ci-formos šaltinis derived/dokumentai.parquet); CI jo neatsisiunčia, todėl jie įrašyti čia.
BLKT_DOCS_GENERAL = 6575883
BLKT_DOCS_LEGAL = 1862272
NAUJI_METAI = 2016


def read_dic(dic):
    # Žymų numeriai yra AF sąrašo indeksai, kurie skiriasi tarp žodynų, todėl juos verčiame į tikrąsias žymes.
    if not dic or not os.path.exists(dic + ".dic"):
        return None
    af = []
    if os.path.exists(dic + ".aff"):
        with open(dic + ".aff", encoding="utf-8", errors="replace") as f:
            rows = [line.split() for line in f if line.startswith("AF ")]
        af = [r[1] for r in rows[1:] if len(r) > 1] if rows and len(rows[0]) > 1 and rows[0][1].isdigit() else [r[1] for r in rows if len(r) > 1]
    their = collections.defaultdict(list)
    with open(dic + ".dic", encoding="utf-8", errors="replace") as f:
        next(f, None)
        for line in f:
            s, _, fl = line.split("\t")[0].strip().partition("/")
            if s:
                if fl.isdigit() and af and 0 < int(fl) <= len(af):
                    fl = af[int(fl) - 1]
                their[s].append(fl)
    return their


def flag_maps(dics):
    # Kaip ~/ispell konverteris: kito žodyno žymes verčiame į mūsų žymes pagal bendrų šaknų dažniausią porą.
    ours = collections.defaultdict(set)
    for fn in DICTS:
        p = os.path.join(ROOT, fn)
        if os.path.exists(p):
            with open(p, "rb") as f:
                for raw in f:
                    e = decode(raw).split("#")[0].strip()
                    if e:
                        s, _, fl = e.partition("/")
                        ours[s].add(fl)
    out = {}
    for k, v in dics.items():
        their = read_dic(v)
        if their is None:
            out[k] = None
            continue
        # Kiekvienam žodynui atskira lentelė, nes jų .aff žymių numeriai reiškia skirtingas galūnių taisykles.
        cnt = collections.defaultdict(collections.Counter)
        for s, fls in their.items():
            if s in ours and len(ours[s]) == 1:
                for x in fls:
                    cnt[x][next(iter(ours[s]))] += 1
        mp = {}
        for x, c in cnt.items():
            (o, n), tot = c.most_common(1)[0], sum(c.values())
            if n >= 3 and n * 2 >= tot:
                mp[x] = o
        out[k] = (their, mp)
    return out


def other_roots(a, kind, forms, stem):
    # Kai žodynas šaknies neturi, bet priima dalį formų, parodome, iš kurios jo šaknies jos kyla, kad būtų aišku, ką pridėti.
    fm = (getattr(a, "fmap", None) or {}).get(kind)
    path = a.semantika if kind == "sem" else a.dml6
    if not fm or not forms or not path:
        return ""
    roots = collections.Counter()
    for line in run(["hunspell", "-i", "UTF-8", "-d", path, "-s"], "\n".join(sorted(forms)) + "\n").splitlines():
        p = line.split()
        if len(p) == 2 and p[1] != stem:
            roots[p[1]] += 1
    out = []
    # Priešdėlinės šaknys (tebeširmas) yra tos pačios šaknies variantai, todėl jas jungiame į trumpesnę (širmas).
    for r in sorted(roots, key=len, reverse=True):
        base = next((r[len(p):] for p in ("tebe", "nebe", "ne", "be", "te") if r.startswith(p) and (r[len(p):] in roots or r[len(p):] in fm[0])), None)
        if base:
            roots[base] += roots.pop(r)
    roots.pop(stem, None)
    for r, _ in roots.most_common(2):
        fl = sorted({fm[1].get(x, "?") for x in fm[0].get(r, []) if x} - {""})
        out.append(f"`{r}/{','.join(fl)}`" if fl else f"`{r}`")
    return " " + ", ".join(out) if out else ""


def zymos_suggestions(a, add, big=False):
    # Siūlymas yra tik pagalba, todėl jo klaida neturi sustabdyti visos ataskaitos.
    try:
        return zymos_run(a, add, big)
    except Exception as e:  # noqa: BLE001
        print(f"žymių siūlymas praleistas: {e!r}", file=sys.stderr)
        return {}


def zymos_run(a, add, big):
    # Naujų įrašų žymes lyginame su analogų siūlymu, nes vien statistinis žymių vertimas retoms žymėms duoda /?.
    # Labai didelio PR įrašai po vieną nevertinami, todėl jiems ir siūlymų neskaičiuojame.
    if not add or big or len(add) > MAX_ENTRIES or not (getattr(a, "dml6", None) or getattr(a, "semantika", None)):
        return {}
    sys.path.insert(0, HERE)
    import zymos
    aff = os.path.join(ROOT, "build", "myspell", "lt_LT.aff")
    if not os.path.exists(aff):
        return {}
    src = zymos.Sources({"dml": a.dml6, "sem": a.semantika}, ROOT)
    groups = collections.defaultdict(list)
    lm = zymos.lemmas_of(src, [stem_of(e) for e in add])
    for e in add:
        groups[lm[stem_of(e)]].append(e)
    # Veiksmažodžio šeima (bendratis, esamasis ir būtasis laikas) pridedama visa, todėl vieno jos įrašo atmetimas liečia ir kitus.
    a.zymos_fam = {e: lem for lem, es in groups.items() if len(es) > 1 for e in es if set(e.partition("/")[2]) & set("TEPY")}
    # PR gali papildyti esamą šeimą (pvz., tik būtojo laiko įrašu), todėl lyginame visą lemos grupę PR šakoje.
    # Šaltiniai šeimą sugrupuoja skirtingai (DLKŽ6 kai kurių asmenuojamų formų neturi), todėl jų grupes jungiame.
    have = collections.defaultdict(set)
    for k in ("dml", "sem"):
        for lem in groups:
            have[lem] |= set(src.groups.get(k, {}).get(lem) or ())
    own = {lem: tuple(sorted(set(es) | have.get(lem, set()))) for lem, es in groups.items()}
    corp = [getattr(a, x, None) for x in ("blkt", "knygos", "kiti_path", "dlkz")]
    files = getattr(a, "lemos_saltinis", None) or []
    res = zymos.score_all(src, sorted(own), aff, corp, exclude_self=True, extra=own, lemma_files=files)
    known = zymos.load_lemmas(files, set(own))
    out = {}
    for lem, es in groups.items():
        rows = res.get(lem) or []
        mine = next((r for r in rows if zymos.key(r[4]) == zymos.key(own[lem])), None)
        # Kai lemų šaltiniai lemą turi, o įrašas jos antraštės neturi (žudynė vietoj žudynės), taškai nesvarbūs: siūlome variantą su lema.
        wrong = lem in known and not zymos.has_head(mine[4], lem) if mine else False
        best = next((r for r in rows if zymos.has_head(r[4], lem)), None) if wrong else (rows[0] if rows else None)
        # Siūlymo įrašai, kuriuos žodynas jau turi (pvz., vyriškoji giminė tame pačiame PR), nėra skirtumas.
        if best and mine and set(best[4]) <= set(mine[4]) | src.entries:
            best = mine
        if best and mine:
            for e in es:
                out[e] = (best, mine, wrong)
    return out


def zymos_better(a, entry):
    # Kitą žymę siūlome tik tada, kai jos variantas surenka bent dviem taškais daugiau, nes mažesnis skirtumas yra triukšmas.
    z = (getattr(a, "zymos", None) or {}).get(entry)
    if not z:
        return None
    best, mine, wrong = z
    import zymos
    if zymos.key(best[4]) != zymos.key(mine[4]) and (wrong or best[0] - mine[0] >= 2.0):
        # Nerastos formos kainuoja taškų, todėl žymės nuėmimą įrankis siūlo per lengvai; jį turi patvirtinti ataskaita su pakeistu įrašu.
        note = " (žymės nuėmimą patikrinkite ataskaita su pakeistu įrašu)" if zymos.removes_flags(best[4], mine[4]) else ""
        return " ".join(best[4]) + note
    return None


def suggest(fm, stem):
    if not fm or stem not in fm[0]:
        return ""
    out = sorted({("/" + fm[1][t] if fm[1].get(t) else "/?") if t else "be žymų" for t in fm[0][stem]})
    return " " + ", ".join(f"`{x}`" for x in out)


def load_knygos(path, wanted):
    # Knygų lentelė (lithuanian-corpora-ci-forms, data/ci-knygos.parquet) papildo BLKT grožine literatūra; vardikliai yra šalia esančiame meta faile.
    if not path or not os.path.exists(path):
        return
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    meta = os.path.splitext(path)[0] + ".meta.json"
    # Be meta failo nėra vardiklių, todėl knygų duomenų nenaudojame.
    if not os.path.exists(meta):
        return
    with open(meta, encoding="utf-8") as f:
        KNYGOS_TOT.update(json.load(f)["ci_knygos"])
    t = pq.read_table(path)
    t = t.filter(pc.is_in(t.column("forma_maz"), value_set=pa.array(sorted(wanted), pa.string())))
    for r in t.to_pylist():
        KNYGOS[r["forma_maz"]] = r


def load_ci_forms(path, wanted):
    # ci-formos lentelėje rūšis dok pakeičiama teisės ir kanceliarijos grupe, nes ji apima ir gov.lt, lrs.lt bei stenogramas.
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    TYPE_NAMES["dok"] = "teisė ir kanceliarija"
    cols = ["kanceliarija" if t == "dok" else t for t in TYPES]
    ycols = [f"k{y}" for y in YEARS] + [f"d{y}" for y in YEARS]
    freq, types = collections.Counter(), {}
    totals, ytot = [0] * len(cols), [0] * len(ycols)
    want = pa.array(sorted(wanted), pa.string())
    # Lentelę skaitome dalimis, nes visa su metų stulpeliais netelpa į CI atminties ribą.
    meta = [c for c in ("dokumentai", "pirmi_metai", "kanceliarija_dok") if c in pq.ParquetFile(path).schema_arrow.names]
    for b in pq.ParquetFile(path).iter_batches(batch_size=200000, columns=["forma_maz", "kiekis"] + cols + ycols + meta):
        freq.update(dict(zip(b.column(0).to_pylist(), b.column(1).to_pylist(), strict=True)))
        for i in range(len(cols)):
            totals[i] += pc.sum(b.column(2 + i)).as_py() or 0
        for i in range(len(ycols)):
            ytot[i] += pc.sum(b.column(2 + len(cols) + i)).as_py() or 0
        if len(want):
            sub = b.filter(pc.is_in(b.column(0), value_set=want)).to_pylist()
            for r in sub:
                types[r["forma_maz"]] = [r[c] for c in cols]
                BLKT_YEARS[r["forma_maz"]] = [r[c] for c in ycols]
                BLKT_META[r["forma_maz"]] = (r.get("dokumentai"), r.get("pirmi_metai"), r.get("kanceliarija_dok"))
    YEAR_TOTALS[:] = ytot
    return freq, types, totals


def load_blkt(path, wanted=()):
    # Tipų dažnius laikome tik reikalingoms formoms, nes visas sąrašas turi 7 mln. eilučių.
    if not path or not os.path.exists(path):
        return None, None, None
    if path.endswith(".parquet"):
        return load_ci_forms(path, set(wanted))
    freq, types, totals = collections.Counter(), {}, [0] * len(TYPES)
    idx = None
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8") as f:
        for line in f:
            p = line.rstrip("\n").split("\t")
            if p[0] == "word":
                idx = [p.index(t) for t in TYPES] if all(t in p for t in TYPES) else None
                continue
            if len(p) < 2 or not p[1].isdigit():
                continue
            w = p[0].lower()
            freq[w] += int(p[1])
            if idx is None and len(p) == 7:
                idx = list(range(2, 7))
            if idx:
                v = [int(p[i]) for i in idx]
                totals = [x + y for x, y in zip(totals, v, strict=True)]
                if w in wanted:
                    old = types.get(w)
                    types[w] = v if old is None else [x + y for x, y in zip(old, v, strict=True)]
    return freq, (types if idx else None), (totals if idx else None)


def where(ws, types, totals):
    # Daugiausia: tipas su didžiausia dalimi; būdingiausia: tipas, kuriame santykinis dažnis didžiausias.
    if types is None:
        return None
    v = [0] * len(TYPES)
    totals = list(totals)
    # Knygų grožinė literatūra papildo BLKT grožinę, o kitos knygos – negrožinę, kad rūšis nepriklausytų vien nuo BLKT.
    book = {"gro": ("grozine", "grozine_zodziai"), "neg": ("kita", "kita_zodziai")}
    for t_, (_, tot) in book.items():
        totals[TYPES.index(t_)] += KNYGOS_TOT.get(tot) or 0
    for w in {x.lower() for x in ws}:
        for i, n in enumerate(types.get(w, ())):
            v[i] += n
        k = KNYGOS.get(w)
        if k:
            for t_, (col, _) in book.items():
                v[TYPES.index(t_)] += k.get(col) or 0
    s = sum(v)
    if s < 3:
        return "", ""
    top = max(range(len(TYPES)), key=lambda i: v[i])
    all_ = sum(totals)
    ratio = [(v[i] / s) / (totals[i] / all_) if totals[i] else 0 for i in range(len(TYPES))]
    rel = max(range(len(TYPES)), key=lambda i: ratio[i])
    return f"{TYPE_NAMES[TYPES[top]]} {round(100 * v[top] / s)} %", f"{TYPE_NAMES[TYPES[rel]]} ×{ratio[rel]:.1f}".replace(".", ",")


KITI_VARDAI = {"dlkt-2025": "DLKT", "matas-v3": "MATAS", "klasius": "KLASIUS", "lki-publicistika": "LKI", "knygos": "knygos"}


def load_kiti(path, want):
    # Kiti tekstynai tik parodo, kur forma dar vartojama; sprendimams naudojamas tik rankomis anotuotas MATAS.
    if not path or not os.path.exists(path):
        return None
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    has_r = "rusis" in pq.ParquetFile(path).schema_arrow.names
    t = pq.read_table(path, columns=["forma_maz", "tekstynas", "kiekis"] + (["rusis"] if has_r else []))
    DLKT_LOADED[0] = True
    if has_r:
        # Kanceliarinės kalbos ppm vardiklis yra visų dokumentų žodžiai, todėl sumas imame iš visos lentelės prieš atranką.
        k = pc.fill_null(t.column("kiekis"), 0)
        KITI_REG_TOT[LEGAL] = pc.sum(pc.if_else(pc.equal(t.column("rusis"), "dok"), k, 0)).as_py() or 0
        KITI_REG_TOT[GEN] = (pc.sum(k).as_py() or 0) - KITI_REG_TOT[LEGAL]
    t = t.filter(pc.is_in(t.column("forma_maz"), value_set=pa_array(sorted(want))))
    out = collections.defaultdict(set)
    reg = collections.defaultdict(collections.Counter)
    rs = t.column("rusis").to_pylist() if has_r else [""] * t.num_rows
    for w, k, n, r in zip(t.column("forma_maz").to_pylist(), t.column("tekstynas").to_pylist(), t.column("kiekis").to_pylist(), rs, strict=True):
        out[w].add(KITI_VARDAI.get(k, k))
        if k == "dlkt-2025":
            DLKT_N[w] += n or 0
        KITI_N[w][KITI_VARDAI.get(k, k)] += n or 0
        reg[w][LEGAL if r == "dok" else GEN] += n or 0
    # Lentelė gali būti skaitoma antrą kartą kitoms formoms, todėl registrų skaičius priskiriame, o ne pridedame.
    if has_r:
        KITI_REG.update(reg)
    return out


def pa_array(xs):
    import pyarrow as pa
    return pa.array(xs, type=pa.string())


def parquet_of(path):
    # Tą pačią lentelę parquet formatu pyarrow skaito greičiau ir tik reikalingais stulpeliais, todėl ją renkamės, kai ji yra šalia.
    if path and path.endswith(".tsv.gz") and os.path.exists(path[: -len(".tsv.gz")] + ".parquet"):
        return path[: -len(".tsv.gz")] + ".parquet"
    return path


def load_matas(path):
    path = parquet_of(path)
    if not path or not os.path.exists(path):
        return None
    words = collections.Counter()
    if path.endswith(".parquet"):
        import pyarrow.parquet as pq
        t = pq.read_table(path, columns=["forma_maz", "kiekis"]).group_by("forma_maz").aggregate([("kiekis", "sum")])
        for w, n in zip(t["forma_maz"].to_pylist(), t["kiekis_sum"].to_pylist(), strict=True):
            if w:
                words[w.lower()] += int(n or 0)
        return words
    if path.endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.endswith(".conllu"):
                    # MATAS v3 yra 196 MB, todėl skaitome eilutėmis, o ne visą failą į atmintį.
                    for line in io.TextIOWrapper(z.open(n), encoding="utf-8", errors="replace"):
                        p = line.split("\t")
                        if len(p) >= 3 and p[0].isdigit():
                            words[p[1].lower()] += 1
        return words
    # Formų sąrašas: forma TAB dažnis, eilutės su # yra komentarai; išvestinė formų lentelė turi antraštę su stulpeliu forma_maz.
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8") as f:
        col, kc = 0, 1
        for i, line in enumerate(f):
            p = line.rstrip("\n").split("\t")
            if i == 0 and "forma_maz" in p:
                col, kc = p.index("forma_maz"), (p.index("kiekis") if "kiekis" in p else None)
                continue
            if line.strip() and not line.startswith("#") and len(p) > col:
                n = p[kc] if kc is not None and len(p) > kc else "1"
                words[p[col].lower()] += int(n) if n.isdigit() else 1
    return words


_STRIP_IDX = {}


def strip_index(freq):
    # Žodis be diakritikų yra dažna klaida, todėl dažnus žodžius indeksuojame ir pagal raides be diakritikų.
    if id(freq) not in _STRIP_IDX:
        idx = collections.defaultdict(list)
        for c, n in freq.items():
            if n >= HIDE_MIN and c.translate(STRIP) != c:
                idx[c.translate(STRIP)].append(c)
        _STRIP_IDX.clear()
        _STRIP_IDX[id(freq)] = idx
    return _STRIP_IDX[id(freq)]


DLKZ_ALL = {}


def load_dlkz(path, want):
    path = parquet_of(path)
    # DML6 Hunspell kai kurių DLKŽ žodžių asmenuojamų formų nepriima, o DLKŽ6 ir Jungtinio tekstyno lentelė jas žymi (dlkz 1).
    # Nepavykęs atsisiuntimas ištrinamas, todėl be failo ataskaita eina toliau be šios lentelės.
    if not path or not os.path.exists(path):
        return set()
    # Lentelė turi 5 mln. eilučių ir reikalinga du kartus, todėl ją skaitome vieną kartą.
    if path not in DLKZ_ALL:
        DLKZ_ALL[path] = read_dlkz(path)
    return DLKZ_ALL[path] & want


def read_dlkz(path):
    import pyarrow.compute as pc
    # Kodas 2 yra vietovardžiai: mažąja raide jų forma gali sutapti su bendriniu žodžiu, todėl imame tik kodą 1.
    if path.endswith(".parquet"):
        import pyarrow.parquet as pq
        tb = pq.read_table(path, columns=["forma_maz", "dlkz"])
        tb = tb.filter(pc.equal(tb.column("dlkz"), 1))
        return set(tb.column("forma_maz").to_pylist())
    from pyarrow import csv as pacsv
    tb = pacsv.read_csv(path, parse_options=pacsv.ParseOptions(delimiter="\t", quote_char=False),
                        convert_options=pacsv.ConvertOptions(include_columns=["forma_maz", "dlkz"], column_types={"forma_maz": "string", "dlkz": "string"}))
    tb = tb.filter(pc.is_in(tb.column("dlkz"), value_set=pa_array(["1"])))
    return set(tb.column("forma_maz").to_pylist())


def load_vlkk(path):
    # VLKK neteiktinas žodis nėra atmetimo priežastis, todėl sąrašas naudojamas tik žymai ir REP pasiūlymui.
    path = parquet_of(path)
    if not path or not os.path.exists(path):
        return None
    out = {}
    if path.endswith(".parquet"):
        import pyarrow.parquet as pq
        t = pq.read_table(path, columns=["forma_maz", "statusas", "teiktina", "saltinis", "zodziu"]).to_pylist()
        for r in t:
            if r["zodziu"] == 1 and r["forma_maz"]:
                out.setdefault(r["forma_maz"], (r["statusas"] or "", r["teiktina"] or "", r["saltinis"] or ""))
        return out
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8") as f:
        rd = csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        for r in rd:
            if r.get("zodziu") == "1" and r.get("forma_maz"):
                out.setdefault(r["forma_maz"], (r.get("statusas", ""), r.get("teiktina", ""), r.get("saltinis", "")))
    return out


# Žodis, kurio rašybos klaidą gali paslėpti kita forma, turi pasitaikyti bent tiek kartų visuose tekstynuose kartu.
HIDE_MIN = 200
HIDE_TOP = [None]


# MATAS yra DLKT dalis, todėl jo pavartojimų prie DLKT nepridedame, kad tas pats tekstas nebūtų skaičiuojamas du kartus.
SUM_SKIP = {"matas-v3", "MATAS"}


def hide_top(freq, knygos, kiti):
    # Vien BLKT praleidžia knygose ir DLKT dažnus žodžius (karininkė), todėl kaimyno dažnis yra visų tekstynų suma.
    if HIDE_TOP[0] is not None:
        return HIDE_TOP[0]
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    sums = []
    # Knygas imame kaip load_knygos: tik su meta failu ir tik leidyklų tekstus, nes OCR klaidos nėra tikri žodžiai.
    books = knygos if knygos and os.path.exists(os.path.splitext(knygos)[0] + ".meta.json") else None
    for path, n in ((books, "leidykla_kiekis"), (kiti, "kiekis")):
        if not path or not os.path.exists(path):
            continue
        names = pq.ParquetFile(path).schema_arrow.names
        if n not in names:
            continue
        t = pq.read_table(path, columns=["forma_maz", n] + (["tekstynas"] if "tekstynas" in names else []))
        if "tekstynas" in names:
            t = t.filter(pc.invert(pc.is_in(t.column("tekstynas"), value_set=pa_array(sorted(SUM_SKIP)))))
        t = pa.table({"forma_maz": t.column("forma_maz"), "kiekis": pc.cast(t.column(n), pa.float64())})
        sums.append(t.group_by("forma_maz").aggregate([("kiekis", "sum")]))
    # Trys šaltiniai: žodis su suma ≥ HIDE_MIN bent viename turi ≥ trečdalį, todėl į Python imame tik tokius kandidatus.
    part = HIDE_MIN // (1 + len(sums)) or 1
    cand = {w for w, n in freq.items() if n >= part}
    for g in sums:
        cand.update(g.filter(pc.greater_equal(g.column("kiekis_sum"), part)).column("forma_maz").to_pylist())
    top = {}
    want = pa_array(sorted(cand))
    extra = collections.Counter()
    for g in sums:
        g = g.filter(pc.is_in(g.column("forma_maz"), value_set=want))
        for w, n in zip(g.column("forma_maz").to_pylist(), g.column("kiekis_sum").to_pylist(), strict=True):
            extra[w] += int(n or 0)
    for w in cand:
        s = freq.get(w, 0) + extra.get(w, 0)
        if s >= HIDE_MIN:
            top[w] = s
    HIDE_TOP[0] = top
    return top


def all_count(w, freq):
    # Formos dažnis visuose tekstynuose; knygų ir kitų tekstynų lentelės įkeltos tik tikrinamoms formoms, o jų ir reikia.
    k = KNYGOS.get(w) or {}
    return freq.get(w, 0) + int(k.get("leidykla_kiekis") or 0) + sum(n for c, n in KITI_N.get(w, {}).items() if c not in SUM_SKIP)


def neighbour(w, freq):
    # Ieškome dažno žodžio per vieną redagavimą: nauja forma gali paslėpti jo rašybos klaidą.
    w = w.lower()
    top = HIDE_TOP[0] if HIDE_TOP[0] is not None else freq
    own = all_count(w, freq)
    best = None
    cands = (set(strip_index(top).get(w.translate(STRIP), ())) | edits1(w)) - {w}
    for c in cands:
        if ending_pair(w, c):
            continue
        n = top.get(c, 0)
        if n >= HIDE_MIN and n >= 100 * max(own, 1) and (best is None or n > best[1]):
            best = (c, n)
    return best


# Linksnių, asmenų ir dalyvių galūnės; jų galai leidžia atskirti kaitymą (nespecialistė – nespecialistų) nuo rašybos klaidos.
ENDINGS = ("a", "as", "ą", "ai", "ais", "am", "ams", "ame", "ė", "ės", "ę", "ėje", "ėms", "ėmis", "ėse", "ei", "ėmė", "ėme", "ėte",
           "i", "į", "is", "ys", "io", "iu", "ių", "iai", "iais", "iam", "iams", "iame", "ioje", "iose", "iumi", "imi", "ims", "yje", "yse",
           "u", "ų", "ui", "us", "uje", "uose", "ums", "umis", "umi", "o", "os", "oms", "omis", "oje", "ose", "ojo", "oji", "e", "es", "y",
           "ti", "tis", "si", "s", "au", "ate", "ome", "ote", "iau", "siu", "sime", "site", "tų", "tum", "čiau", "kime", "kite",
           "ąs", "ęs", "usi", "ęsi", "ųsi", "ąją", "ąjį", "ųjų", "ieji", "osios", "ajam", "ojoje", "uoju", "ąsias", "iesiems")
END_TAILS = {e[-i:] for e in ENDINGS for i in range(1, min(len(e), 3) + 1)} | {""}


def ending_pair(a, b):
    # Bendra ≥ 4 raidžių pradžia ir skirtingi tik galūnių galai rodo kitą tos pačios lemos formą, o ne rašybos klaidą.
    # Skirtumas vien diakritikuose (galėtu – galėtų) yra dažna rašybos klaida, todėl tokia pora niekada nelaikoma kaitymu.
    if a.translate(STRIP) == b.translate(STRIP):
        return False
    i, n = 0, min(len(a), len(b))
    while i < n and a[i] == b[i]:
        i += 1
    return i >= 4 and a[i:] in END_TAILS and b[i:] in END_TAILS


def edits1(w, letters=None):
    # Visi vieno redagavimo variantai: įterpta, pakeista, praleista arba sukeista raidė.
    out = set()
    for i in range(len(w) + 1):
        for c in letters or ALPHABET:
            out.add(w[:i] + c + w[i:])
            if i < len(w):
                out.add(w[:i] + c + w[i + 1:])
        if i < len(w):
            out.add(w[:i] + w[i + 1:])
        if i < len(w) - 1:
            out.add(w[:i] + w[i + 1] + w[i] + w[i + 2:])
    return out


# Iki tiek formų kaimynus randame tikrindami jų redagavimus; daugiau formų apsimoka dažnų žodžių rodyklė.
HIDE_DIRECT = 20000


def hide_map(words, freq):
    top = HIDE_TOP[0] if HIDE_TOP[0] is not None else {w: n for w, n in freq.items() if n >= HIDE_MIN}
    sidx = strip_index(top)
    words = {w.lower() for w in words}
    if len(words) <= HIDE_DIRECT:
        # Rodyklė visiems dažniems žodžiams užima apie 1,5 GB, todėl įprastam PR tikriname tik jo formų redagavimus.
        # Dažnuose žodžiuose būna ir ne lietuviškų raidžių (w, õ), todėl įterpiame visas jose esančias raides.
        letters = sorted({ch for c in top for ch in c})
        near = {w: {c for c in edits1(w, letters) if c in top} for w in words}
    else:
        # Kaimynus ieškome per dažnų žodžių raktų rodyklę, nes milijonų formų redagavimų perrinkimas per lėtas.
        dels, trans = collections.defaultdict(list), collections.defaultdict(list)
        for c in top:
            for i in range(len(c)):
                dels[c[:i] + c[i + 1:]].append(c)
                if i < len(c) - 1 and c[i] != c[i + 1]:
                    trans[c[:i] + c[i + 1] + c[i] + c[i + 2:]].append(c)
        near = {}
        for w in words:
            cs = set(dels.get(w, ())) | set(trans.get(w, ()))
            for i in range(len(w)):
                k = w[:i] + w[i + 1:]
                if k in top:
                    cs.add(k)
                # Pakeista raidė: to paties ilgio žodis, kuris skiriasi tik i-tąja raide.
                cs.update(c for c in dels.get(k, ()) if len(c) == len(w) and c[:i] == w[:i] and c[i + 1:] == w[i + 1:])
            near[w] = cs
    out = {}
    for w, cs in near.items():
        cs = {c for c in (cs | set(sidx.get(w.translate(STRIP), ()))) - {w} if not ending_pair(w, c)}
        # Retumo ribą (svoris < 50) taiko skaitytojai, nes tekstynų svoriai dar neapskaičiuoti; čia tik santykis su kaimynu.
        own = all_count(w, freq)
        best = max(((c, top[c]) for c in cs if top[c] >= 100 * max(own, 1)), key=lambda x: (x[1], x[0]), default=None)
        if best:
            out[w] = best
    return out


def changed_entries(base):
    raw = subprocess.run(["git", "diff", "-U0", base, "--"] + DICTS, capture_output=True, cwd=ROOT, check=True).stdout
    add, rem = [], []
    for line in (decode(b) for b in raw.split(b"\n")):
        if line.startswith(("+++", "---")):
            continue
        if line[:1] in "+-":
            s = line[1:].strip()
            if s and not s.startswith("#"):
                (add if line[0] == "+" else rem).append(s.split()[0])
    # Eilutė, kuri pasikeitė tik koduote, yra ir pridėta, ir pašalinta, todėl jas atmetame.
    ca, cr = collections.Counter(add), collections.Counter(rem)
    return list((ca - cr).elements()), list((cr - ca).elements())


# Matuota: vienas įrašas užtrunka apie 45 ms, todėl 5000 įrašų analizė telpa į kelias minutes.
MAX_ENTRIES = 5000
SAMPLE_FORMS = 3000


def entry_forms(entry, dic, tmp):
    # Kiekvieną įrašą išskleidžiame atskirai, kad žinotume, kurios formos priklauso būtent jam.
    p = os.path.join(tmp, "e.dic")
    with open(p, "w", encoding="utf-8") as f:
        f.write("1\n" + entry + "\n")
    out = subprocess.run(["unmunch", p, dic + ".aff"], capture_output=True, check=False, cwd=ROOT).stdout.decode("utf-8", "replace")
    return {w for w in out.split() if w}


def accepted(raw, dic):
    # unmunch nežino didžiųjų raidžių taisyklių, todėl formas tikriname Hunspell vienu kvietimu visiems įrašams.
    allw = sorted(set().union(*raw.values())) if raw else []
    bad = hunspell_list(dic, allw) if allw else set()
    return {k: sorted(ws - bad) for k, ws in raw.items()}


def stem_of(entry):
    return entry.split("/", 1)[0]


def distance(a, b):
    # Damerau-Levenšteino atstumas su sukeitimu, kad rastume taisymo poras.
    a, b = a.lower(), b.lower()
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            c = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + c)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


PAIR_LIMIT = 250000


def pairs(add, rem):
    # Pašalintą ir pridėtą įrašą su panašia šaknimi laikome vienu taisymu; ta pati šaknis (pvz., pakeistos žymės) poruojama iš karto.
    exact = collections.defaultdict(list)
    for x in add:
        exact[stem_of(x)].append(x)
    cand = []
    for r in rem:
        for x in exact.get(stem_of(r), ()):
            cand.append((0, r, x))
    # Eilutė be / (pvz., šūdintiTNX) yra sugadintas įrašas, todėl jį poruojame su tuo pačiu įrašu, kuriame / pridėtas.
    slash = {x.replace("/", "", 1): x for x in add if "/" in x}
    for r in rem:
        if "/" not in r and r in slash:
            cand.append((0, r, slash[r]))
    # Panašių šaknų paieška tikrina visas poras, todėl dideliam PR ją praleidžiame, kad CI neužtruktų dešimtis minučių.
    if len(add) * len(rem) <= PAIR_LIMIT:
        for r in rem:
            for x in add:
                if stem_of(r) != stem_of(x) and abs(len(stem_of(r)) - len(stem_of(x))) <= 2:
                    dist = distance(stem_of(r), stem_of(x))
                    if dist <= 2:
                        cand.append((dist, r, x))
    cand.sort()
    used_r, used_a, out = set(), set(), []
    for dist, r, x in cand:
        # Trumpa šaknis per du pakeitimus pasiekia daug nesusijusių žodžių, todėl jai leidžiame tik vieną.
        short = min(len(stem_of(r)), len(stem_of(x)))
        if dist <= (1 if short <= 4 else 2) and dist < short and r not in used_r and x not in used_a:
            used_r.add(r)
            used_a.add(x)
            out.append((r, x))
    return out


def entry_lines(base, head=None):
    # Įrašo eilutė PR pakeitimuose: pridėtiems dabartinis numeris (R), pašalintiems bazės numeris (L).
    rng = [base]
    # GitHub numeruoja eilutes pagal PR šaką ir atšakojimo tašką, o ne pagal bandomąjį sujungimą.
    if head and valid_ref(head):
        mb = subprocess.run(["git", "merge-base", base, head], capture_output=True, text=True, check=False, cwd=ROOT).stdout.strip()
        rng = [mb or base, head]
    raw = subprocess.run(["git", "diff", "-U0"] + rng + ["--"] + DICTS, capture_output=True, cwd=ROOT, check=True).stdout
    loc, path, ol, nl = {}, None, 0, 0
    for line in (decode(b) for b in raw.split(b"\n")):
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("--- "):
            continue
        elif line.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", line)
            ol, nl = int(m.group(1)), int(m.group(2))
        elif line[:1] in ("+", "-") and path:
            s = line[1:].strip()
            if s and not s.startswith("#"):
                key = (line[0], s.split()[0])
                loc.setdefault(key, (path, nl if line[0] == "+" else ol))
            if line[0] == "+":
                nl += 1
            else:
                ol += 1
    return loc


def has_dic(prefix):
    # Atsisiuntimas gali palikti tik vieną poros failą, o Hunspell be kito failo sustoja su klaida.
    return bool(prefix) and os.path.exists(prefix + ".dic") and os.path.exists(prefix + ".aff")


def cmd_changes(a):
    a.base = resolve_base(a.base)
    if not a.base:
        msg = "Bazės nėra, todėl ataskaitos nėra."
        print(msg)
        # Workflow visada skaito šiuos failus, todėl juos sukuriame ir be ataskaitos.
        if a.pilna:
            write_file(a.pilna, msg + "\n")
        if getattr(a, "santrauka", None):
            write_file(a.santrauka, msg + "\n")
        if a.csv:
            write_file(a.csv, "")
        return 0
    matas = load_matas(a.matas)
    MATAS_N[0] = matas
    # Tik prisegtų Semantikos ir DLKŽ6 žodynų atsakymai tinka kitiems paleidimams; PR šakos žodynas kaskart kitas.
    HCACHE["dir"] = getattr(a, "patikros_podelis", None) or getattr(a, "podelis", None)
    if HCACHE["dir"]:
        os.makedirs(HCACHE["dir"], exist_ok=True)
        HCACHE["dics"] = {d for d in (a.semantika, a.dml6) if d and has_dic(d)}
        hunspell_prune(HCACHE["dir"], HCACHE["dics"])
    tmp = tempfile.mkdtemp(prefix="ispell-lt-")
    try:
        # PR šakos ir bazės žodynai nepriklausomi, todėl juos renkame ir išskleidžiame lygiagrečiai.
        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            head_f, wt_f = ex.submit(build_head), ex.submit(build_base, a.base, tmp)
            head, wt = head_f.result(), wt_f.result()
        base = os.path.join(wt, "build", "myspell", "lt_LT")
        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            # Variantų formos kaskart kitos, todėl podėlyje laikome tik bazės formas, su kuriomis lyginami visi variantai.
            bf_f, hf_f = ex.submit(forms, base, os.path.join(tmp, "b.txt"), getattr(a, "podelis", None)), ex.submit(forms, head, os.path.join(tmp, "h.txt"))
            bf, hf = bf_f.result(), hf_f.result()
        new, lost = comm_both(bf, hf)
        # Žodyno dydis rodo pakeitimo kainą programoms, todėl jį rodome šalia formų pokyčio.
        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            mem = tuple(ex.map(hunspell_mem, (base, head)))
        a.size = {"forms": (int(run(["wc", "-l", bf]).split()[0]), int(run(["wc", "-l", hf]).split()[0])),
                  "roots": (dic_roots(base + ".dic"), dic_roots(head + ".dic")),
                  "dic": (os.path.getsize(base + ".dic"), os.path.getsize(head + ".dic")),
                  "mem": mem}
        # unmunch nežino didžiųjų raidžių taisyklių, todėl patikriname tikru Hunspell; keturi kvietimai nepriklausomi, todėl vyksta lygiagrečiai.
        with concurrent.futures.ThreadPoolExecutor(4) as ex:
            nb_, nh_, lh_, lb_ = (ex.submit(hunspell_list, d, ws) for d, ws in ((base, new), (head, new), (head, lost), (base, lost)))
            new = sorted((nb_.result() & set(new)) - nh_.result()) if new else []
            lost = sorted((lh_.result() & set(lost)) - lb_.result()) if lost else []
        add, rem = changed_entries(a.base)
        ef = {}
        # Labai didelio PR įrašų po vieną nevertiname: ataskaita lieka formų lygio.
        if len(add) <= MAX_ENTRIES and len(rem) <= MAX_ENTRIES:
            ef = accepted({("+", e): entry_forms(e, head, tmp) for e in add}, head)
            ef.update(accepted({("-", e): entry_forms(e, base, tmp) for e in rem}, base))
        allf = {w for ws in ef.values() for w in ws}
        chk = set(new) | set(lost)
        big = len(chk) > BIG_CHANGE
        st = sorted({stem_of(e) for _, e in ef})
        LEMMA.update(lemmas(st, (a.dml6, a.semantika)))
        # Kiekvienas žodynas tikrinamas vienu kvietimu visoms reikalingoms formoms, o abu žodynai lygiagrečiai su BLKT skaitymu.
        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            sem_f = ex.submit(hunspell_list, a.semantika, sorted(allf | (set() if big else chk))) if has_dic(a.semantika) else None
            dml_f = ex.submit(hunspell_list, a.dml6, sorted(allf | set(st) | (set() if big else chk))) if has_dic(a.dml6) else None
            freq, types, totals = load_blkt(a.blkt, {w.lower() for w in allf | set(new) | set(lost)})
            FREQ[0] = freq
            TYPES_REF[0] = types or {}
            GEN_TOTAL[0] = sum(totals[i] for i in GENERAL) if totals else 0
            load_knygos(getattr(a, "knygos", None), {w.lower() for w in allf | set(new) | set(lost)})
            sem_all = sem_f.result() if sem_f else None
            dml_all = dml_f.result() if dml_f else None
        sem = allf - sem_all if sem_all is not None else None
        dml = None
        if dml_all is not None:
            dz = load_dlkz(getattr(a, "dlkz", None), {w.lower() for w in allf})
            dml = {"stems": set(st) - dml_all, "forms": (allf - dml_all) | {w for w in allf if w.lower() in dz}}
        a.lines = entry_lines(a.base, a.head)
        a.kiti = load_kiti(getattr(a, "kiti_path", None), {w.lower() for w in allf | set(new) | set(lost)})
        a.fmap = flag_maps({"sem": a.semantika, "dml": a.dml6})
        a.zymos = zymos_suggestions(a, add, big)
        # Dingusios formos irgi galėjo slėpti klaidas, o jų atidengimas yra nauda, todėl kaimynus ieškome abiem kryptimis.
        if freq is not None:
            hide_top(freq, getattr(a, "knygos", None), getattr(a, "kiti_path", None))
        a.hmap = hide_map(list(new) + list(lost), freq) if freq is not None else None
        if big:
            # Milijonų formų Hunspell patikra trunka valandą, todėl tikriname BLKT formas, galimai slepiančias klaidas ir kitų formų imtį.
            # Formos su knygų ar DLKT dažniu turi svorį naudai ir kainai, todėl jas tikriname visas; be BLKT lieka tik imtis.
            fq, hm = freq or {}, a.hmap or {}
            rest = sorted(w for w in chk if not fq.get(w.lower(), 0) and w.lower() not in hm and w.lower() not in KNYGOS and not any(KITI_N.get(w.lower(), {}).values()))
            chk = (chk - set(rest)) | set(random.Random(0).sample(rest, min(CHECK_SAMPLE, len(rest))))
            a.checked = chk
        # Bendram įvertinimui reikia žinoti, kurias pasikeitusias formas priima Semantika.
        if chk and not big:
            if sem_all is not None:
                a.sem_rej = sem_all & chk
            if dml_all is not None:
                a.dml_rej = dml_all & chk
        elif chk:
            with concurrent.futures.ThreadPoolExecutor(2) as ex:
                sf = ex.submit(hunspell_list, a.semantika, sorted(chk)) if has_dic(a.semantika) else None
                df = ex.submit(hunspell_list, a.dml6, sorted(chk)) if has_dic(a.dml6) else None
                if sf:
                    a.sem_rej = sf.result()
                if df:
                    a.dml_rej = df.result()
        if getattr(a, "dml_rej", None) and getattr(a, "dlkz", None):
            # Bendras pokytis tikrą formą atpažįsta taip pat kaip įrašų lentelė: DLKŽ6 lentelės forma nelaikoma atmesta.
            dzc = load_dlkz(a.dlkz, {w.lower() for w in a.dml_rej})
            a.dml_rej = {w for w in a.dml_rej if w.lower() not in dzc}
        if new or lost:
            a.roots = {"+": stems(head, [w for w in new if w in chk]), "-": stems(base, [w for w in lost if w in chk])}
            a.dicfl = {"+": dic_flags(head), "-": dic_flags(base)}
            # Dingusių formų šaknis imame iš bazės, todėl ir jų šaltinio įrašus skaitome iš bazės failų.
            a.srcent = {"+": source_entries(), "-": source_entries(wt)}
            # Nuoroda veda į PR head versiją, o CI kopija yra sujungimo versija, todėl eilutes skaitome iš head.
            a.srclines = {"+": src_lines(ROOT, getattr(a, "head", None)), "-": src_lines(wt)}
        print(report(a, add, rem, new, lost, ef, freq, matas, sem, types, totals, dml, load_vlkk(getattr(a, "vlkk", None))))
        if a.pilna:
            with open(a.pilna, "w", encoding="utf-8") as f:
                f.write(a.full_md + "\n")
        if getattr(a, "santrauka", None):
            write_file(a.santrauka, getattr(a, "santrauka_md", "") + "\n")
        if a.csv:
            with open(a.csv, "w", encoding="utf-8", newline="") as f:
                csv.writer(f).writerows(a.csv_rows)
        if a.sakniu_csv and getattr(a, "root_rows", None):
            with open(a.sakniu_csv, "w", encoding="utf-8", newline="") as f:
                csv.writer(f).writerows(a.root_rows)
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", os.path.join(tmp, "bazė")], cwd=ROOT, capture_output=True, check=False)
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


def num(n):
    return "" if n is None else str(n)


def general(cw, types, totals, sem_share=False):
    # Dažnį sudedame per visas pasikeitusias formas, o kiekvieną mažosiomis raidėmis skaičiuojame vieną kartą.
    v = [0] * len(TYPES)
    for w in {x.lower() for x in cw}:
        for i, n in enumerate(types.get(w, ())):
            v[i] += n
    ks = [KNYGOS[w] for w in {x.lower() for x in cw} if w in KNYGOS]
    kg, kk, kn = (sum(k[c] or 0 for k in ks) for c in ("grozine", "kita", f"nuo_{NAUJI_METAI}"))
    # Kriterijų dažnis apima ir knygas, nes BLKT beveik neturi grožinės literatūros.
    bendr = sum(v[i] for i in GENERAL) + kg + kk
    tot_b = (sum(totals[i] for i in GENERAL) + (KNYGOS_TOT.get("grozine_zodziai") or 0) + (KNYGOS_TOT.get("kita_zodziai") or 0)) or 1
    src_names = entry_sources(cw, sem_share)
    srcs = len(src_names)
    gi = TYPES.index("gro")
    other = [i for i in GENERAL if i != gi]
    gt = totals[gi] + (KNYGOS_TOT.get("grozine_zodziai") or 0)
    ot = sum(totals[i] for i in other) + (KNYGOS_TOT.get("kita_zodziai") or 0)
    d0 = {"ppm_groz": (v[gi] + kg) * 1e6 / gt if gt else None, "ppm_kita": (sum(v[i] for i in other) + kk) * 1e6 / ot if ot else None,
          "knygos": max((k["knygos"] or 0 for k in ks), default=0), "kn_new": kn}
    d = {"bendr": bendr, "dok": v[DOK], "ppm": bendr * 1e6 / tot_b, "ppm_all": sum(v) * 1e6 / (sum(totals) or 1), "sources": srcs, "source_names": src_names,
         "new": False, "short": False, "ppm_recent": None, "trend": "", **d0}
    # Dokumentų skaičius imamas didžiausias iš formų, nes tas pats tekstas gali turėti kelias formas; tai apatinė riba.
    ms = [BLKT_META[w] for w in {x.lower() for x in cw} if w in BLKT_META]
    d["docs"] = max((m[0] or 0 for m in ms), default=0)
    # Calibre turi ir klaidingų leidimo metų (pvz., 101), todėl imame tik tikėtinus metus.
    d["first"] = min([y for y in [m[1] for m in ms] + [k.get("pirmi_metai") for k in ks] if y and 1500 <= y <= 2100], default=None)
    # Tekstų dalis: BLKT tekstai ir knygos, kuriuose yra dažniausia forma; tai apatinė riba.
    d["docs_pct"] = (d["docs"] + d["knygos"]) * 100 / (BLKT_DOCS + (KNYGOS_TOT.get("knygos") or 0))
    if YEAR_TOTALS:
        yd = [0] * (2 * len(YEARS))
        for w in {x.lower() for x in cw}:
            for i, n in enumerate(BLKT_YEARS.get(w, ())):
                yd[i] += n
        y, dy = yd[:len(YEARS)], yd[len(YEARS):]
        # Mažų metų (1990–1999, nebaigti 2026) vienas pavartojimas duoda didelį ppm, todėl lyginame tik didelius metus.
        big = [i for i, t in enumerate(YEAR_TOTALS[:len(YEARS)]) if t >= YEAR_MIN_WORDS]
        y, dy, tots = [y[i] for i in big], [dy[i] for i in big], [YEAR_TOTALS[i] for i in big]
        rec, old = sum(y[-RECENT:]), sum(y[:-RECENT])
        rt, ot = sum(tots[-RECENT:]) or 1, sum(tots[:-RECENT]) or 1
        d["ppm_recent"] = rec * 1e6 / rt
        # Dažnis nuo 2016 m. neapima DLKT (tekstai iki ~2015 m.), todėl rodo, ar žodis vartojamas dabar.
        ny = [i for i, yy in enumerate(YEARS) if yy >= NAUJI_METAI]
        ntot = sum(YEAR_TOTALS[i] for i in ny) + (KNYGOS_TOT.get(f"nuo_{NAUJI_METAI}_zodziai") or 0)
        d["ppm_2016"] = (sum(yd[i] for i in ny) + d["kn_new"]) * 1e6 / ntot if ntot else None
        d["new"] = rec >= SOURCE_MIN and rec * ot >= 2 * old * rt
        # Vienas ilgas tekstas gali kartoti žodį šimtus kartų, todėl trumpalaikiškumą matuojame tekstų, ne pavartojimų skaičiumi.
        pd = [n * 1e6 / t for n, t in zip(dy, tots, strict=True)]
        # Kriterijus liepia palaukti metus, todėl trumpalaikis tik žodis, kurio viršūnė paskutiniuose dvejuose metuose; senesnė viršūnė rodo, kad žodis išliko.
        d["short"] = bool(pd) and sum(dy) >= 20 and max(pd) * 2 > sum(pd) and pd.index(max(pd)) >= len(pd) - 2
        old_ok = old >= SOURCE_MIN and old * rt >= 2 * rec * ot
        # Kriterijų laiko kategorijos: trumpalaikis svarbiausias, nes jam siūlome palaukti metus.
        d["trend"] = ("trumpalaikis" if d["short"] else "dažnėja" if d["new"] else "retėja" if old_ok
                      else "pastovus" if rec + old >= SOURCE_MIN else "")
    return d


def facts(key, ws, new, lost, freq, matas, sem, types, totals, dml=None, budget=None, vlkk=None, kiti=None):
    # Vieno įrašo įrodymai skaičiuojami tik pasikeitusioms formoms, nes kitas formas vis tiek priima kiti įrašai.
    # Sprendimai remiasi visais tekstynais, todėl ir formos dažnis yra visų tekstynų suma, ne vien BLKT.
    f = (lambda w: all_count(w.lower(), freq)) if freq is not None else (lambda w: None)
    changed = set(new if key[0] == "+" else lost)
    cw = [w for w in ws if w in changed]
    d = {"forms": ws, "total": len(ws), "n": len(cw), "changed": len(cw)}
    # Nauda yra tekstynų vidurkio dažnis (BLKT pavartojimų atitikmuo), kaip ir bendrame pokytyje.
    d["blkt"] = round(sum(wt(w, freq) for w in cw)) if freq is not None else None
    d["blkt_changed"] = d["blkt"]
    d["seen"] = sum(1 for w in cw if f(w)) if freq is not None else None
    d["matas"] = sum(1 for w in cw if w.lower() in matas) if matas is not None else None
    d["sem"] = sum(1 for w in cw if w in sem) if sem is not None else None
    # Kiti tekstynai: MATAS ir, jei įkelti, DLKT, KLASIUS, LKI publicistika; skaičiuojame formas, kurias turi bent vienas.
    kv = collections.Counter()
    nk = 0
    for w in cw:
        names = set(kiti.get(w.lower(), ())) if kiti is not None else set()
        if matas is not None and w.lower() in matas:
            names.add("MATAS")
        nk += bool(names)
        kv.update(names)
    d["kiti"] = nk if (kiti is not None or matas is not None) else None
    d["kiti_vardai"] = [k for k, _ in kv.most_common()]
    d["dml6"] = sum(1 for w in cw if w in dml["forms"]) if dml is not None else None
    d["dml6_stem"] = stem_of(key[1]) in dml["stems"] if dml is not None else None
    d["stem_lost"] = stem_of(key[1]) in changed
    d["where"] = where(ws, types, totals) if types is not None else None
    sem_share = bool(d["sem"] is not None and d["n"] and d["sem"] * 4 >= d["n"])
    d.update(general(cw, types, totals, sem_share) if types is not None and totals else {"ppm": None})
    d["unknown"] = sum(1 for w in cw if not is_real(w, sem is not None and w in sem, dml is not None and w in dml["forms"]))
    # Forma tikra jau su vienu pavartojimu dviejuose tekstynuose, o įrašo šaltiniui reikia daugiau, todėl formų šaltinius rodome atskirai.
    fs = set().union(*(form_sources(w, sem is not None and w in sem) for w in cw)) if cw else set()
    d["form_src"] = [x for x in ("BLKT", "knygos", "KLASIUS", "LKI", GROUP) if x in fs]
    d["vlkk"] = vlkk.get(stem_of(key[1]).lower()) if vlkk else None
    # Dažniausios formos rikiuojamos tekstynų vidurkiu, kaip ir nauda, todėl knygose vartojamos formos neatsilieka.
    d["top"] = sorted(ws, key=lambda w: -(wt(w, freq) if freq is not None else 0))[:4]
    d["risky"] = []
    d["checked"] = True
    if freq is not None:
        own = {w.lower() for w in ws}
        # Forma, kurią vis tiek priima kitas įrašas, klaidos nei paslepia, nei atidengia.
        for w in cw:
            # Kaimynų paieška brangi, todėl visai ataskaitai taikome bendrą ribą.
            if budget is not None:
                if budget["n"] <= 0 or time.time() > budget["until"]:
                    budget["cut"] = True
                    d["checked"] = False
                    break
                budget["n"] -= 1
            nb = neighbour(w, freq)
            # Tikra forma nėra klaida; retumą vertiname tekstynų vidurkiu, o ne vien BLKT.
            if nb and wt(w, freq) < 50 and nb[0] not in own and not is_real(w, sem is not None and w in sem, dml is not None and w in dml["forms"]):
                d["risky"].append((w, f(w), nb[0], nb[1], dml is not None and w in dml["forms"]))
        d["risky"].sort(key=lambda x: -x[3])
    return d


def hide_cost(d):
    # Nerasta forma vis tiek gali paslėpti klaidą, todėl ji kainuoja bent vieną pavartojimą.
    return round(sum(max(wt(r[0], FREQ[0] or {}), 1) for r in d["risky"]))


def too_costly(cost, d):
    # Klaidingas įspėjimas pigesnis už praleistą klaidą, todėl kaina lyginama su trečdaliu naudos, kaip ir rankinėje peržiūroje.
    return bool(cost) and 3 * cost >= (d["blkt"] or 0)


def known(d):
    # Žodis žinomas, kai jį turi ≥ 2 nepriklausomi tekstynai arba bent ketvirtadalis formų yra tikros.
    return d.get("sources", 0) >= 2 or bool(d["n"] and (d["n"] - d["unknown"]) * 4 >= d["n"])


REASONS = {
    "nėra formų": "įrašas neduoda nė vienos formos; patikrinkite žymes.",
    "slepia daugiau, nei duoda": "formos, kurios gali būti dažno žodžio klaidos, pasitaiko ne rečiau nei trečdalis visų įrašo formų, o žodžio nepatvirtina nei ≥ 2 nepriklausomi tekstynai, nei tikros formos.",
    "slepia, bet žinomas": "formos, kurios gali būti dažno žodžio klaidos, pasitaiko ne rečiau nei trečdalis visų įrašo formų, bet žodį turi ≥ 2 nepriklausomi tekstynai arba bent ketvirtadalis formų tikros; spręskite pagal kontekstą.",
    "dingsta esami žodžiai": "su šiuo įrašu žodyno surinkimas kitaip skaido esamus žodžius, o jų dingstančios formos BLKT pasitaiko ne rečiau nei trečdalis įrašo formų.",
    "nėra BLKT": "BLKT dažnių nėra, todėl botas nesiūlo.",
    "paieška nebaigta": "slepiamų klaidų paieška pasiekė laiko ar formų ribą prieš šį įrašą.",
    "trūksta žodynų": "sprendimui reikia MATAS, Semantikos ar DLKŽ6, bet jie neįkelti.",
    "nieko nekeičia": "visas formas jau priima kiti įrašai, todėl įrašas perteklinis.",
    "DLKŽ žodis": "DLKŽ6 žodynas šaknį priima; DLKŽ žodžius pridedame be dažnio ribų.",
    "DLKŽ žodis, nežinomos formos": "DLKŽ6 šaknį priima, bet daugiau nei ketvirtadalio formų nėra tikros formos; patikrinkite žymes.",
    "DLKŽ žodis, slepia klaidas": "DLKŽ6 šaknį priima, bet DLKŽ6 neturimos formos slepia dažnų žodžių klaidas, o jų BLKT ne mažiau nei trečdalis naudos; patikrinkite žymes.",
    "dažnas": f"formos bendrinėje kalboje (BLKT be dokumentų ir knygos) pasitaiko ≥ {fppm(PPM_FREQUENT)} ppm.",
    "vartojamas keliuose šaltiniuose": f"≥ {fppm(PPM_USED)} ppm bendrinėje kalboje ir ≥ 2 nepriklausomi tekstynai (dideliuose ≥ {SOURCE_MIN}, mažuose ≥ {SMALL_MIN} pavartojimai).",
    "srities žodis": f"≥ {fppm(PPM_USED)} ppm visame BLKT, bet daugiau nei pusė pavartojimų yra dokumentuose (teisės ir kanceliarijos tekstuose); tinka srities žodynui.",
    "labai retas": f"bendrinėje kalboje < {fppm(PPM_RARE)} ppm, o DLKŽ6 žodžio neturi.",
    "retas, vienas šaltinis": f"bendrinėje kalboje < {fppm(PPM_USED)} ppm ir tik viena tekstų rūšis ar tekstynas, o DLKŽ6 žodžio neturi.",
    "vartojamas, vienas šaltinis": f"{fppm(PPM_USED)}–{fppm(PPM_FREQUENT)} ppm, bet tik viena tekstų rūšis ar tekstynas; sprendžia žmogus.",
    "retas, keli šaltiniai": f"{fppm(PPM_RARE)}–{fppm(PPM_USED)} ppm, bet keliuose šaltiniuose; sprendžia žmogus.",
    "trumpalaikis": "žodis yra ≥ 20 BLKT tekstų, o daugiau nei pusė metinių dažnių (tekstų su žodžiu ppm pagal metus) sumos tenka vieniems iš paskutinių dvejų metų; palaukiame metus ir vertiname dar kartą.",
    "dažnėja": f"paskutinių {RECENT} metų dažnis bent 2 kartus didesnis nei ankstesnių, o naujausių metų dažnis ≥ {fppm(PPM_FREQUENT)} ppm arba ≥ {fppm(PPM_USED)} ppm keliuose šaltiniuose.",
    "nėra BLKT rūšių": "BLKT faile nėra tekstų rūšių, todėl bendrinės kalbos dažnio nėra.",
    "niekas nedingsta": "pašalinto įrašo formas vis tiek priima kiti įrašai.",
    "vartojamas žodis": "formas turi ≥ 2 nepriklausomi tekstynai (DLKT, MATAS ir Semantika kartu yra vienas).",
    "DLKŽ6 turi": "DLKŽ6 žodynas šaknį priima; DLKŽ žodžių nešaliname.",
    "slepia klaidas": "žodis neturi tikrų formų, DLKŽ6 jo neturi, o jo formos slepia dažnų žodžių klaidas; tokias formas šaliname.",
    "tikros formos, vienas šaltinis": "dalis formų tikros, bet jas patvirtina tik vienas nepriklausomas tekstynas; tikro žodžio automatiškai nešaliname.",
    "retas, klaidų neslepia": "žodis neturi tikrų formų ir klaidų neslepia; tikro žodžio dėl retumo nešaliname, todėl nurodykite, kodėl įrašas klaidingas.",
    "retas, bet žinomas žodis": "žodis retas ir klaidų neslepia, o Semantika jį priima; šalinti nėra naudos.",
    "sugadinta eilutė pataisyta": "senoje eilutėje trūko / tarp šaknies ir žymų, todėl ji davė tik vieną beprasmę formą; pataisa atkuria įrašą.",
    "DLKŽ6 turi formų": "DLKŽ6 priima bent ketvirtadalį dingstančių formų; DLKŽ žodžių nešaliname.",
    "DLKŽ6 turi dalį formų": "DLKŽ6 priima dalį dingstančių formų; gali būti DLKŽ žodis, kurio kitų formų DML6 nepriima.",
    "niekas nesikeičia": "priimamos formos tos pačios (pvz., pakeista žymių tvarka), todėl pakeitimas nekenkia.",
    "tvarka, kalbos pokyčio nėra": "visos pasikeitusios formos nevartojamos nė viename tekstyne ir nė viena nėra galima klaida, todėl pakeitimas kalbos nekeičia.",
    "taisymas teisingas": "naujos formos BLKT dažnesnės už senas.",
    "taisymas klaidingas": "senos formos BLKT dažnesnės už naujas.",
    "gerina": "šaknis ta pati, keičiasi tik žymos; sumažėję klaidingi įspėjimai ir praleistos klaidos (ppm) daugiau nei trigubai viršija padidėjusius.",
    "blogina": "šaknis ta pati, keičiasi tik žymos; padidėję klaidingi įspėjimai ir praleistos klaidos (ppm) yra ne mažiau nei trečdalis sumažėjusių.",
    "nekenkia": "šaknis ta pati, keičiasi tik žymos; vartojamos formos nesikeičia.",
    "daug nepatvirtintų formų": "atsirado ≥ 100 nepatvirtintų formų, o nauda < 0,025 ppm, todėl pagerėjimo įrodymų per mažai.",
    "maži skaičiai": "dingusios tikros formos tekstynuose nepasitaiko, o kaina < 0,0025 ppm (mažiau nei 10 formų po vieną pavartojimą), todėl skaičiai per maži sprendimui.",
    "šeimos įrašas atmestas": "atmestas kitas tos pačios veiksmažodžio šeimos įrašas, todėl be jo paradigma liktų nepilna; pridėkite visą šeimą arba nė vieno jos įrašo.",
    "siūloma kita žyma": "DLKŽ6 ar Semantikos analogų įrašai su kita žyme apima daugiau tekstyne rastų formų arba kuria mažiau tuščių formų; patikrinkite siūlymą.",
}


def verdict_add(d):
    # Grąžina ženklą, žodį, priežasties raktą (REASONS) ir papildomą tekstą pagal docs/kriterijai-issue.md.
    if not d["total"]:
        return "⚠️", "patikrinti", "nėra formų", ""
    lb = d.get("lost_blkt", 0)
    if lb and too_costly(lb, d):
        ex = ", ".join(f"*{w}*" for w in d["lost_by"][:3])
        return "❌", "atmesti", "dingsta esami žodžiai", f"{ex} (formų {len(d['lost_by'])}, kaina {rel(lb)} ppm, nauda {rel(d['blkt'])} ppm)"
    if not d["changed"]:
        return "❌", "atmesti", "nieko nekeičia", ""
    # DLKŽ žodį pridedame be dažnio ribų ir nepaisant slepiamų klaidų, jei žymos nekuria nežinomų formų.
    if d.get("dml6_stem"):
        # DLKŽ6 neturima forma, kuri slepia klaidą, rodo klaidingą žymą, nes tikros DLKŽ formos išimtį turi.
        bad = [r for r in d["risky"] if not r[4]]
        if bad and too_costly(round(sum(max(wt(r[0], FREQ[0] or {}), 1) for r in bad)), d):
            w, n, nb, m, _ = bad[0]
            return "⚠️", "patikrinti", "DLKŽ žodis, slepia klaidas", f"*{w}* ({n}) → *{nb}* ({m})"
        if d["unknown"] * 4 > d["n"]:
            return "⚠️", "patikrinti", "DLKŽ žodis, nežinomos formos", f"(nežinomų {d['unknown']} iš {d['n']})"
        if d["unknown"] and not d.get("checked", True):
            return "⚠️", "patikrinti", "paieška nebaigta", ""
        return "✅", "priimti", "DLKŽ žodis", ""
    cost = hide_cost(d)
    if d["risky"] and too_costly(cost, d):
        w, n, nb, m = d["risky"][0][:4]
        ex = f"*{w}* ({n}) → *{nb}* ({m}); slepiamų formų {rel(cost)} ppm, nauda {rel(d['blkt'])} ppm"
        # Kai žodį patvirtina MATAS ar Semantika, slepiamos formos dažnai yra tikri žodžiai, todėl sprendžia žmogus.
        if known(d):
            return "⚠️", "patikrinti", "slepia, bet žinomas", ex
        return "❌", "atmesti", "slepia daugiau, nei duoda", ex
    if d["blkt"] is None:
        return "⚠️", "patikrinti", "nėra BLKT", ""
    # Kai slepiamų klaidų paieška nebaigta, nežinome, ar įrašas neslepia klaidų, todėl nepriimame.
    if not d.get("checked", True):
        return "⚠️", "patikrinti", "paieška nebaigta", ""
    if d.get("ppm") is None:
        return "⚠️", "patikrinti", "nėra BLKT rūšių", ""
    # Be DLKŽ6 nežinome, ar retas žodis yra DLKŽ žodis, kurį pridedame be ribų.
    if d.get("dml6_stem") is None and d["ppm"] < PPM_FREQUENT:
        return "⚠️", "patikrinti", "trūksta žodynų", ""
    if d.get("short"):
        return "⚠️", "patikrinti", "trumpalaikis", f"({fppm(d['ppm'])} ppm)"
    ppm = f"({fppm(d['ppm'])} ppm, šaltinių {d['sources']})"
    if d["ppm"] >= PPM_FREQUENT:
        return "✅", "priimti", "dažnas", ppm
    # Žodis, kurio daugiau teisės ir kanceliarijos tekstuose nei kitur, eina į srities žodyną, net jei jį turi keli tekstynai.
    if d["ppm_all"] >= PPM_USED and d["dok"] > d["bendr"]:
        return "⚠️", "patikrinti", "srities žodis", f"(dokumentuose {spaced(round(d['dok']))}, kitur {spaced(round(d['bendr']))})"
    if d["ppm"] >= PPM_USED and d["sources"] >= 2:
        return "✅", "priimti", "vartojamas keliuose šaltiniuose", ppm
    # Naujas žodis vertinamas pagal naujausių metų dažnį, todėl gali būti pridėtas, nors visame tekstyne dar retas.
    if d.get("new") and d["ppm_recent"] > d["ppm"] and (d["ppm_recent"] >= PPM_FREQUENT or (d["ppm_recent"] >= PPM_USED and d["sources"] >= 2)):
        return "✅", "priimti", "dažnėja", f"({fppm(d['ppm'])} ppm, naujausių {RECENT} metų {fppm(d['ppm_recent'])} ppm, šaltinių {d['sources']})"
    if d["ppm"] < PPM_RARE:
        return "❌", "atmesti", "labai retas", ppm
    if d["ppm"] < PPM_USED and d["sources"] < 2:
        return "❌", "atmesti", "retas, vienas šaltinis", ppm
    if d["ppm"] >= PPM_USED:
        return "⚠️", "patikrinti", "vartojamas, vienas šaltinis", ppm
    return "⚠️", "patikrinti", "retas, keli šaltiniai", ppm


def verdict_rem(d):
    if not d["total"]:
        return "⚠️", "patikrinti", "nėra formų", ""
    if not d["changed"]:
        return "✅", "priimti", "niekas nedingsta", ""
    if d["blkt"] is None:
        return "⚠️", "patikrinti", "nėra BLKT", ""
    # DLKŽ žodžių nešaliname, kad ir kokie reti jie būtų.
    if d["dml6_stem"] and d.get("stem_lost", True):
        return "❌", "atmesti", "DLKŽ6 turi", ""
    # DML6 kartais priima tik dalį DLKŽ žodžio formų (pvz., ne dūlijo), todėl dingstančios DLKŽ6 formos irgi saugo įrašą.
    if d["dml6"]:
        if d["dml6"] * 4 >= d["n"]:
            return "❌", "atmesti", "DLKŽ6 turi formų", f"({d['dml6']} iš {d['n']})"
        return "⚠️", "patikrinti", "DLKŽ6 turi dalį formų", f"({d['dml6']} iš {d['n']})"
    if d.get("sources", 0) >= 2:
        return "❌", "atmesti", "vartojamas žodis", f"(šaltiniai: {', '.join(d['source_names'])})"
    # Be MATAS ar DLKŽ6 nežinome, ar retas žodis tikras, todėl šalinimo nesiūlome.
    if d["matas"] is None or d["dml6_stem"] is None:
        return "⚠️", "patikrinti", "trūksta žodynų", ""
    # Tikrų formų turintis žodis nešalinamas automatiškai, net jei jį patvirtina tik vienas tekstynas.
    if d["n"] - d["unknown"] > 0:
        return "⚠️", "patikrinti", "tikros formos, vienas šaltinis", f"(tikrų {d['n'] - d['unknown']} iš {d['n']})"
    # Žodyno tikslas yra praktiškas tikrinimas: retas žodis, kuris slepia dažno žodžio klaidas, daugiau kenkia nei padeda.
    if d["risky"]:
        return "✅", "priimti", "slepia klaidas", ""
    if not d.get("checked", True):
        return "⚠️", "patikrinti", "paieška nebaigta", ""
    # Semantika yra tik vienas šaltinis, todėl vien jos neužtenka šalinimui sustabdyti.
    if d["sem"]:
        return "⚠️", "patikrinti", "retas, bet žinomas žodis", ""
    # Tikro žodžio dėl retumo nešaliname, o ar įrašas klaidingas, botas nežino.
    return "⚠️", "patikrinti", "retas, klaidų neslepia", ""


def verdict_pair(old, nw, slash_fix=False):
    # Kai nei sena, nei nauja pusė formų nekeičia (pvz., surikiuotos žymės), tai tvarkymas, o ne perteklinis įrašas.
    if not old["changed"] and not nw["changed"] and nw["total"]:
        return "✅", "priimti", "niekas nesikeičia", ""
    va = verdict_add(nw)
    # Sugadinta eilutė duoda tik šiukšlę, todėl jos pataisą vertiname tik pagal žalą, o ne pagal žodžio dažnį.
    if slash_fix:
        if va[2] in ("slepia daugiau, nei duoda", "dingsta esami žodžiai", "DLKŽ žodis, slepia klaidas"):
            return va
        return "✅", "priimti", "sugadinta eilutė pataisyta", ""
    # Jei senas formas vis tiek priima kiti įrašai, tai ne taisymas, o tik pridėjimas.
    if va[0] == "⚠️" or va[2] in ("slepia daugiau, nei duoda", "dingsta esami žodžiai") or not old["changed"]:
        return va
    # Jei naujas įrašas naujų formų neprideda (pvz., išimta žymė), tai ne taisymas, o formų pašalinimas.
    if not nw["changed"]:
        return verdict_rem(old)
    o, n = old["blkt_changed"], nw["blkt_changed"]
    if o is None or n is None:
        return "⚠️", "patikrinti", "nėra BLKT", ""
    if n > o or (n == o and known(nw)):
        return "✅", "priimti", "taisymas teisingas", ""
    return "❌", "atmesti", "taisymas klaidingas", ""


COLORS = {"❌": "red", "⚠️": "orange", "✅": "green", "⚪": "gray"}


def colored(text, icon):
    # Spalvotas formulės tekstas nesilaužia ir gauna slinkties juostą, todėl spalvą rodo tik ženklas ✅, ⚠️ ar ❌.
    bare = icon.replace("\N{VARIATION SELECTOR-16}", "")
    if text.startswith(bare):
        return f"**{icon}{text[len(bare):]}**"
    return f"*{text}*"


# Trumpi priežasčių pavadinimai lentelei; pilni lieka CSV faile.
SHORT = {
    "nėra formų": "be formų", "dingsta esami žodžiai": "dingsta žodžiai", "nieko nekeičia": "dublis",
    "DLKŽ žodis, slepia klaidas": "DLKŽ, slepia", "DLKŽ žodis, nežinomos formos": "DLKŽ, žymos", "paieška nebaigta": "nebaigta",
    "DLKŽ žodis": "DLKŽ", "slepia, bet žinomas": "slepia, žinomas", "slepia daugiau, nei duoda": "slepia",
    "nėra BLKT": "be BLKT", "nėra BLKT rūšių": "be rūšių", "trūksta žodynų": "be žodynų", "trumpalaikis": "trumpalaikis",
    "dažnas": "dažnas", "srities žodis": "srities", "vartojamas keliuose šaltiniuose": "vartojamas", "dažnėja": "dažnėja",
    "labai retas": "labai retas", "retas, vienas šaltinis": "retas, vienas", "vartojamas, vienas šaltinis": "vartojamas, vienas",
    "retas, keli šaltiniai": "retas, keli", "niekas nedingsta": "dublis", "DLKŽ6 turi": "DLKŽ", "DLKŽ6 turi formų": "DLKŽ formos",
    "DLKŽ6 turi dalį formų": "DLKŽ dalis", "vartojamas žodis": "vartojamas", "tikros formos, vienas šaltinis": "vienas šaltinis",
    "slepia klaidas": "slepia", "retas, bet žinomas žodis": "tik Semantika", "retas, klaidų neslepia": "retas, neslepia",
    "niekas nesikeičia": "tvarkymas", "sugadinta eilutė pataisyta": "pataisyta eilutė", "taisymas teisingas": "taisymas",
    "taisymas klaidingas": "blogas taisymas", "gerina": "gerina", "blogina": "blogina", "nekenkia": "nekenkia",
    "maži skaičiai": "maži skaičiai", "daug nepatvirtintų formų": "daug netikrų", "siūloma kita žyma": "kita žyma", "šeimos įrašas atmestas": "šeima atmesta",
    "tvarka, kalbos pokyčio nėra": "tvarka",
}
def src_lines(root, rev=None):
    # Šaltinio įrašų eilutės pagal šaknį, kad ataskaita galėtų rodyti nuorodą į įrašą faile.
    out = collections.defaultdict(list)
    for fn in DICTS:
        p = os.path.join(root, fn)
        data = None
        if rev:
            r = subprocess.run(["git", "-C", root, "show", f"{rev}:{fn}"], capture_output=True, check=False)
            data = r.stdout if r.returncode == 0 else None
        if data is None and os.path.exists(p):
            with open(p, "rb") as f:
                data = f.read()
        for i, raw in enumerate((data or b"").split(b"\n"), 1):
            e = decode(raw).split("#")[0].strip()
            if e:
                out[e.split("/")[0]].append((fn, i, e))
    return out


def entry_url(a, kind, fn, i):
    # Naujos formos ateina iš PR šakos, o dingusios iš bazės, todėl nuoroda veda į atitinkamą versiją.
    sha = getattr(a, "head", None) if kind == "+" else getattr(a, "base", None)
    if not getattr(a, "pr_url", None) or not sha:
        return None
    return f"{a.pr_url.split('/pull/')[0]}/blob/{sha}/{fn}#L{i}"


def dup_link(a, short, label, entry, what):
    # Dublio atveju rodome nuorodą į kitą to paties žodžio įrašą PR šakoje, kad būtų matyti, kas formas jau priima.
    if label not in ("nieko nekeičia", "niekas nedingsta"):
        return short
    lines = (getattr(a, "srclines", None) or {}).get("+") or {}
    own = entry.strip()
    for fn, i, e in lines.get(stem_of(entry), []):
        # Pridėtas įrašas pats yra PR šakoje, todėl jo eilutės neimame.
        if label == "nieko nekeičia" and e == own:
            continue
        url = entry_url(a, "+", fn, i)
        return f"[{short}]({url})" if url else short
    return short


def vlkk_text(d):
    # VLKK žyma sprendimo nekeičia: ji tik parodo teiktiną formą, kurią galima įrašyti į REP.
    v = d.get("vlkk")
    if not v:
        return ""
    kind = {"sandara": "didžioji klaida (daryba)", "svetimybe": "didžioji klaida (svetimybė)", "vertinys": "didžioji klaida (vertinys)"}.get(v[0], v[0])
    return f"VLKK: {kind}" + (f", teiktina *{v[1]}* (galima REP)" if v[1] else "")


LEMMA = {}
NOM_END = ("ti", "tis", "as", "is", "ys", "us")


def lemmas(words, dics):
    # ekalba ieško tik antraštinio žodžio, todėl įrašo šaknį (širmo, dūlija) verčiame į antraštinį žodį per DLKŽ6, paskui Semantiką.
    out = {}
    for path in dics:
        todo = [w for w in words if w not in out]
        if not todo or not path or not has_dic(path):
            continue
        for line in run(["hunspell", "-i", "UTF-8", "-d", path, "-s"], "\n".join(todo) + "\n").splitlines():
            p = line.split()
            if len(p) == 2 and (p[0] not in out or p[1] == p[0]):
                out[p[0]] = p[1]
    return out


VLKK_SVET = {"a": "11259-neteiktinos-svetimybes-aa", "ą": "11259-neteiktinos-svetimybes-aa", "b": "11271-neteiktinos-svetimybes-bb",
             "c": "11272-neteiktinos-svetimybes-cc-cc", "č": "11272-neteiktinos-svetimybes-cc-cc", "d": "11273-neteiktinos-svetimybes-dd",
             "e": "11274-neteiktinos-svetimybes-ee-ee", "ę": "11274-neteiktinos-svetimybes-ee-ee", "ė": "11274-neteiktinos-svetimybes-ee-ee",
             "f": "11275-neteiktinos-svetimybes-ff", "g": "11276-neteiktinos-svetimybes-gg", "h": "11277-neteiktinos-svetimybes-hh",
             "i": "11279-neteiktinos-svetimybes-ii-yy-jj", "į": "11279-neteiktinos-svetimybes-ii-yy-jj", "y": "11279-neteiktinos-svetimybes-ii-yy-jj",
             "j": "11279-neteiktinos-svetimybes-ii-yy-jj", "k": "11280-neteiktinos-svetimybes-kk", "l": "11281-neteiktinos-svetimybes-ll",
             "m": "11282-neteiktinos-svetimybes-mm", "n": "11283-neteiktinos-svetimybes-nn-oo", "o": "11283-neteiktinos-svetimybes-nn-oo",
             "p": "11284-neteiktinos-svetimybes-pp", "r": "11285-neteiktinos-svetimybes-rr", "s": "11286-neteiktinos-svetimybes-ss",
             "š": "11287-neteiktinos-svetimybes-ss", "t": "11289-neteiktinos-svetimybes-tt"}


def vlkk_url(word, v):
    # Svetimybių sąrašas suskirstytas pagal pirmą raidę, o klaidų sąrašo vertiniai turi savo puslapį, todėl nuoroda veda į tikslų puslapį.
    if len(v) > 2 and v[2] == "vlkk-svetimybes":
        return "https://vlkk.lt/konsultacijos/" + VLKK_SVET.get(word[:1].lower(), "11290-neteiktinos-svetimybes-vv-zz-zz")
    if v[0] == "vertinys":
        return "https://vlkk.lt/aktualiausios-temos/didziosios-klaidos/zodyno/neteiktini-vertiniai"
    return "https://vlkk.lt/aktualiausios-temos/didziosios-klaidos/zodyno"


def ekalba(stem):
    # Be antraštinio žodžio ieškome pagal pradžią su *, nes asmenuojama forma (dūlija) žodyne randama tik per bendratį (dūlyti).
    # Tikriniai vardai (PostgreSQL) ir trumpos šaknys ieškomi visu žodžiu, nes jų pradžia rastų per daug kitų žodžių.
    lemma = LEMMA.get(stem) or (stem if stem.endswith(NOM_END) or len(stem) <= 4 or stem[:1].isupper() else stem[:max(3 if stem.endswith(("ja", "jo")) else 4, len(stem) - 3)] + "*")
    q = urllib.parse.quote(lemma, safe="*")
    return (f"[LKŽ](https://ekalba.lt/lietuviu-kalbos-zodynas/?paieska={q}) "
            f"[DLKŽ](https://ekalba.lt/dabartines-lietuviu-kalbos-zodynas/?paieska={q})")


# Rodyklė aukštyn prie mažėjančio skaičiaus klaidina, todėl reikšmę žymime žodžiu, o šaltinio balsą – varnele ar kryželiu.
GOOD = "$\\color{green}{\\text{geriau}}$"
WORSE = "$\\color{red}{\\text{blogiau}}$"
YES = "$\\color{green}{\\checkmark}$"
NO = "$\\color{red}{\\times}$"


MAX_MATH = 470
# Veiksmažodžių PR turi šimtus tūkstančių formų, o pilna paieška jiems trunka kelias minutes, todėl riba didelė.
RISK_LIMIT = 400000
SIZE_LIMIT_PCT = 10
RISK_SECONDS = 900


def math_count(text):
    return len(re.findall(r"\$[^$\n]+\$", text))


def plain(text):
    # Kai formulių per daug, GitHub jų neatvaizduoja, todėl paliekame tik jų tekstą ir paprastas rodykles.
    def one(m):
        t = m.group(1)
        t = t.replace("\\checkmark", "✓").replace("\\times", "✗").replace("\\ ", " ")
        t = re.sub(r"\\color\{\w+\}", "", t)
        t = re.sub(r"\\text(?:sf)?", "", t)
        t = re.sub(r"\\([\\{}$%#&_^~])", r"\1", t.replace("{", "").replace("}", "")) if "\\" in t else t.replace("{", "").replace("}", "")
        return t
    return re.sub(r"\$([^$\n]+)\$", one, text)


def hid_counts(old, nw):
    # Pašalinto įrašo formos vėl leidžia pažymėti dažno žodžio klaidą, o pridėto formos ją paslepia.
    gone = {r[0] for r in old["risky"]} if old else set()
    came = {r[0] for r in nw["risky"]} if nw else set()
    return len(came - gone), len(gone - came)


def hidden(old, nw):
    # Slepiamų formų dažnis ppm, kaip ir kaina: kiekviena forma bent vienas pavartojimas, nes nerasta klaida vis tiek gali atsirasti.
    gone = {r[0] for r in old["risky"]} if old else set()
    came = {r[0] for r in nw["risky"]} if nw else set()
    c = rel(round(sum(max(wt(w, FREQ[0] or {}), 1) for w in came - gone))) + f" ({len(came - gone)})"
    g = rel(round(sum(max(wt(w, FREQ[0] or {}), 1) for w in gone - came))) + f" ({len(gone - came)})"
    if came - gone and not gone - came:
        return valued(-1, f"+{c}")
    if gone - came and not came - gone:
        return valued(1, f"−{g}")
    if gone or came:
        return f"+{c} / −{g}" if came != gone else ""
    return ""


def signals(kind, d, old=None):
    # Ženklas rodo, ar šaltinis palaiko pakeitimą (žalia varnelė) ar jam prieštarauja (raudonas kryželis); be ženklo šaltinis sprendimo nelemia.
    s = {"blkt": 0, "matas": 0, "sem": 0, "dml6": 0}
    if kind == "-":
        if not d["changed"]:
            return s
        if d.get("ppm") is not None:
            s["blkt"] = -1 if d["ppm"] >= PPM_RARE else 1
        # Kiekvienas šaltinis balsuoja: žodžio nebuvimas palaiko pašalinimą, buvimas jam prieštarauja.
        if d.get("sources") is not None:
            # Šalinimą stabdo ≥ 2 nepriklausomi tekstynai; vienas tekstynas sprendimo nelemia.
            s["matas"] = -1 if d["sources"] >= 2 else (1 if not d["sources"] else 0)
        if d["dml6_stem"] is not None:
            s["dml6"] = -1 if d["dml6_stem"] or d["dml6"] else 1
        if d["sem"] is not None:
            s["sem"] = -1 if d["sem"] else 1
        return s
    if d["blkt"] is not None:
        p = d.get("ppm")
        use = 0 if p is None else (1 if p >= PPM_USED else (-1 if p < PPM_RARE else 0))
        s["blkt"] = -1 if d["risky"] and too_costly(hide_cost(d), d) else use
    # Kaip ir šalinant, kiekvienas žodynas balsuoja: formų buvimas palaiko pridėjimą, nebuvimas jam prieštarauja.
    if d["n"]:
        if d["sem"] is not None:
            s["sem"] = 1 if d["sem"] else -1
        # Keli nepriklausomi tekstynai palaiko pridėjimą, o jų nebuvimas naujam žodžiui neprieštarauja.
        if d.get("sources") is not None:
            s["matas"] = 1 if d["sources"] >= 2 else 0
        # DLKŽ6 senesnis už naujus žodžius, todėl naujo žodžio jame nebuvimas pridėjimui neprieštarauja.
        if d["dml6"] is not None:
            s["dml6"] = 1 if d["dml6"] else 0
    if kind == "~" and old is not None and d["blkt_changed"] is not None and old["blkt_changed"] is not None:
        o, n = old["blkt_changed"], d["blkt_changed"]
        s["blkt"] = 1 if n >= 10 and n >= 10 * max(o, 1) else (-1 if o >= 10 and o >= 10 * max(n, 1) else 0)
    return s


# Šaltinių kriterijai, kurie gali lemti ❌ ar ⚠️; raudonas kryželis rodomas tik tada, nes vien retumas viename šaltinyje sprendimo nelemia.
TRIGGERS = {
    "blkt": {"labai retas", "retas, vienas šaltinis", "slepia daugiau, nei duoda", "slepia, bet žinomas", "taisymas klaidingas"},
    "matas": {"retas, vienas šaltinis", "vartojamas, vienas šaltinis", "vartojamas žodis", "tikros formos, vienas šaltinis"},
    "dml6": {"DLKŽ6 turi", "DLKŽ6 turi formų", "DLKŽ6 turi dalį formų"},
    "sem": {"retas, bet žinomas žodis"},
}


def shown_signals(sg, v):
    return {k: (s if s > 0 or (v[0] in ("❌", "⚠️") and v[2] in TRIGGERS.get(k, ())) else 0) for k, s in sg.items()}


def marked(v, value):
    # Formulėje tik ženklas, o tekstas lieka paprastas ir laužiasi, todėl siaurame stulpelyje nėra slinkties juostos.
    if not v:
        return value
    return f"{YES if v > 0 else NO} {value}"


def valued(v, value):
    # Reikšmė lieka paprastu tekstu, o spalvotas žodis pasako kryptį, todėl formulių mažiau ir jos nesilaužia.
    if not v:
        return value
    return f"{value} {GOOD if v > 0 else WORSE}"


def blame(D, ef, lost, freq):
    # Nauja bazė gali pakeisti esamų žodžių skaidymą, todėl dingusią formą priskiriame įrašui, kurio forma yra jos galas.
    idx = collections.defaultdict(list)
    for k, ws in ef.items():
        if k[0] == "+":
            for w in ws:
                idx[w.lower()].append(k)
    own = {w for k, ws in ef.items() if k[0] == "-" for w in ws}
    for w in lost:
        if w in own:
            continue
        lw = w.lower()
        ks = set()
        for i in range(1, len(lw) - 3):
            # Kitaip skaidomi tik žodžiai su priešdėliais, todėl kitokios pradžios (pvz. vie-namas) įrašui nepriskiriame.
            if PREFIX_RE.fullmatch(lw[:i]):
                ks.update(idx.get(lw[i:], ()))
        for k in ks:
            D[k].setdefault("lost_by", []).append(w)
    for d in D.values():
        if d.get("lost_by"):
            f = (lambda x: freq.get(x.lower(), 0)) if freq is not None else (lambda x: 0)
            d["lost_by"].sort(key=lambda x: -f(x))
            d["lost_blkt"] = round(sum(wt(x, freq or {}) for x in d["lost_by"]))


def credit(D, ef, new, partner):
    # Pakeitus žymas sutrauka.py kitaip jungia priešdėlinius įrašus, todėl atsiradusią formą priskiriame įrašui, kurio forma yra jos galas.
    idx = collections.defaultdict(set)
    for k, ws in ef.items():
        t = partner.get(k)
        if t:
            for w in ws:
                idx[w.lower()].add(t)
    own = {w for k, ws in ef.items() if k[0] == "+" for w in ws}
    for w in new:
        if w in own:
            continue
        lw = w.lower()
        ks = set()
        for i in range(1, len(lw) - 3):
            if PREFIX_RE.fullmatch(lw[:i]):
                ks.update(idx.get(lw[i:], ()))
        for k in ks:
            D[k].setdefault("gained_by", []).append(w)


def flags_facts(old, nw, new, lost, freq, matas, sem_rej, dml_rej, checked=None, hmap=None):
    # Žymų keitimas veikia ir kitus įrašus, todėl vertiname visas jam priskirtas formas taip pat kaip bendrą pokytį.
    newset, lostset = set(new), set(lost)
    g = sorted({w for w in nw["forms"] if w in newset} | set(nw.get("gained_by", [])))
    lo = sorted({w for w in old["forms"] if w in lostset} | set(nw.get("lost_by", [])))
    fx = overall(g, lo, freq, matas, sem_rej, dml_rej, checked, hmap)
    if fx is None:
        return None
    d = dict(nw)
    S = fx["src"]
    d.update({"flags": fx, "g": g, "l": lo, "g_own": len({w for w in nw["forms"] if w in newset}), "l_own": len({w for w in old["forms"] if w in lostset}), "n": len(g) + len(lo), "changed": len(g) + len(lo), "risky": [],
              "blkt": fx["benefit"], "blkt_changed": None, "lost_blkt": fx["cost"],
              "matas": sum(1 for w in S if S[w]["matas"]) if matas is not None else None,
              "sem": sum(1 for w in S if S[w]["sem"]) if sem_rej is not None else None,
              "dml6": sum(1 for w in S if S[w]["dml6"]) if dml_rej is not None else None})
    return d


def verdict_flags(m):
    # Žymų keitimą vertiname tais pačiais matais kaip bendrą pokytį, nes jis keičia daug formų iš karto.
    icon = measure_verdict(m["nauda"], m["kaina"])[0]
    word, label = {"❌": ("atmesti", "blogina"), "✅": ("priimti", "gerina")}.get(icon, ("priimti", "nekenkia"))
    return ("✅" if icon == "⚪" else icon), word, label, f"nauda {fppm(m['nauda'])} ppm, kaina {fppm(m['kaina'])} ppm"


PREFIX_RE = re.compile(r"(ne|nebe|be|te|tebe)?(ap|api|at|ati|į|iš|nu|pa|par|per|pra|pri|su|už)?(si)?")


def overall(new, lost, freq, matas, sem_rej, dml_rej=None, checked=None, hmap=None):
    # Tikru žodžiu laikome formą, kurią turi MATAS arba priima Semantika ar DLKŽ6; kitos dingusios formos dažniausiai yra klaidos.
    if freq is None or (matas is None and sem_rej is None and dml_rej is None):
        return None

    # Formos dažnis visuose tekstynuose, nes netikrintos formos yra tos, kurių neturi nė vienas tekstynas.
    def f(w):
        return all_count(w.lower(), freq)

    def src(w):
        s = {"matas": matas is not None and w.lower() in matas, "sem": sem_rej is not None and w not in sem_rej,
             "dml6": dml_rej is not None and w not in dml_rej}
        s["real"] = is_real(w, s["sem"], s["dml6"])
        return s

    # Didelio pokyčio žodynais tikriname tekstynų formas ir imtį, o netikrintų formų dažnis visada 0, todėl nauda nesikeičia.
    if checked is None:
        new_c, new_u, lost_c, lost_u = list(new), [], list(lost), []
    else:
        new_c, new_u = [w for w in new if w in checked], [w for w in new if w not in checked]
        lost_c, lost_u = [w for w in lost if w in checked], [w for w in lost if w not in checked]
    S = {w: src(w) for w in new_c + lost_c}
    # Dažnas kaimynas, kuris pats yra nauja forma (teisėkūras → teisėkūros), nėra paslėpta klaida.
    newl = {w.lower() for w in new}
    lostl = {w.lower() for w in lost}

    def real(w):
        return S[w]["real"]

    g_real, g_other = [w for w in new_c if real(w)], [w for w in new_c if not real(w)]
    l_real, l_err = [w for w in lost_c if real(w)], [w for w in lost_c if not real(w)]

    def ratio(ws):
        # Netikrintų formų dažnis 0, todėl tikrų dalį jose vertiname pagal patikrintas formas, kurių neturi nė vienas tekstynas.
        z = [w for w in ws if not f(w)]
        return sum(1 for w in z if real(w)) / len(z) if z else 0

    rn, rl = ratio(new_c), ratio(lost_c)
    cnt = {"g_real": len(g_real) + round(len(new_u) * rn), "l_real": len(l_real) + round(len(lost_u) * rl)}
    cnt["g_other"] = len(new) - cnt["g_real"]
    cnt["l_err"] = len(lost) - cnt["l_real"]
    hits, hide, hide_n, scale = [], 0.0, 0.0, 0
    if hmap is not None:
        # Visų naujų formų kaimynai jau rasti, o jų šaltiniai patikrinti, todėl skaičius tikslus.
        hits = [(w, f(w)) + hmap[w.lower()] for w in g_other if wt(w, freq) < 50 and w.lower() in hmap and hmap[w.lower()][0] not in newl]
        hide, hide_n = sum(max(wt(w, freq), 1) for w, _, _, _ in hits), len(hits)
    # Be kaimynų rodyklės slepiamų klaidų dažnis skiriasi tekstynuose rastoms ir nerastoms formoms, todėl kiekvieną grupę imame ir dauginame atskirai.
    groups = () if hmap is not None else ([w for w in g_other if 0 < f(w) < 50], [w for w in g_other if not f(w)])
    rnd = random.Random(0)
    for grp in groups:
        if not grp:
            continue
        zero = not f(grp[0])
        total = len(grp) + (len(new_u) * (1 - rn) if zero else 0)
        smp = rnd.sample(grp, min(SAMPLE_FORMS, len(grp)))
        h = [(w, f(w)) + nb for w in smp for nb in [neighbour(w, freq)] if nb and nb[0] not in newl]
        k = total / len(smp)
        scale = max(scale, k)
        hits += h
        hide += sum(max(wt(w, freq), 1) for w, _, _, _ in h) * k
        hide_n += len(h) * k
    d = {"g_real": g_real, "g_other": g_other, "l_real": l_real, "l_err": l_err, "hits": hits, "scale": scale, "src": S,
         "hide": round(hide), "hide_n": round(hide_n), "cnt": cnt, "est": bool(new_u or lost_u),
         "has": {"matas": matas is not None, "sem": sem_rej is not None, "dml6": dml_rej is not None}}
    # Dingusi klaidą slėpusi forma atidengia klaidą, todėl nauda skaičiuojama taip pat kaip naujos slepiančios formos kaina.
    uncov = [(w, f(w)) + hmap[w.lower()] for w in l_err if wt(w, freq) < 50 and w.lower() in hmap and hmap[w.lower()][0] not in lostl] if hmap is not None else []
    uw = {w for w, _, _, _ in uncov}
    d["uncov"], d["uncover"] = uncov, round(sum(max(wt(w, freq), 1) for w in uw))
    d["l_err_plain"] = [w for w in l_err if w not in uw]
    d["benefit"] = round(sum(wt(w, freq) for w in g_real) + sum(wt(w, freq) for w in d["l_err_plain"])) + d["uncover"]
    d["l_real_blkt"] = round(sum(wt(w, freq) for w in l_real))
    # Dingęs tikras žodis kainuoja bent vieną pavartojimą, nes tekstynai jo galėjo tiesiog neužfiksuoti.
    d["cost"] = round(sum(max(wt(w, freq), 1) for w in l_real)) + round(len(lost_u) * rl) + d["hide"]
    return d


GEN, LEGAL = "bendr", "kanc"
REG_NAMES = {GEN: "Bendrinė kalba", LEGAL: "Kanceliarinė kalba"}
# Teisės ir kanceliarijos žodyno failo įrašai skirti tiems tekstams, todėl jų sprendimą lemia kanceliarinė kalba.
TEISE = "lietuviu.teise"
# Nevartojamų formų šuolis rodo žymas, kurios kuria kalboje nesančias formas; jos didina žodyną ir gali paslėpti klaidas, todėl sprendžia žmogus.
BLOAT_PP, BLOAT_FORMS = 20, 1000
# Mažiau nei maždaug vienas pavartojimas 100 mln. žodžių: tekstynai tokio pokyčio neatskiria nuo atsitiktinumo.
NEZYMU_PPM = 0.01
KITI_REG, KITI_REG_TOT = {}, {GEN: 0, LEGAL: 0}
USE = {}


def form_use(w, totals):
    w = w.lower()
    if w in USE:
        return USE[w]
    v = [x or 0 for x in (TYPES_REF[0].get(w) or [0] * len(TYPES))]
    k = KNYGOS.get(w) or {}
    r = KITI_REG.get(w) or {}
    tot = totals or [0] * len(TYPES)
    kt = (KNYGOS_TOT.get("grozine_zodziai") or 0) + (KNYGOS_TOT.get("kita_zodziai") or 0)
    # Kiekvienas šaltinis sveria vienodai, kad didelis BLKT neužgožtų knygų ir kitų tekstynų; trūkstamas šaltinis vidurkio nemažina.
    gen = [n * 1e6 / t for n, t in ((sum(v[i] for i in GENERAL), sum(tot[i] for i in GENERAL)), ((k.get("grozine") or 0) + (k.get("kita") or 0), kt), (r.get(GEN, 0), KITI_REG_TOT[GEN])) if t]
    legal = [n * 1e6 / t for n, t in ((v[DOK], tot[DOK]), (r.get(LEGAL, 0), KITI_REG_TOT[LEGAL])) if t]
    # Forma, kurios nėra nė viename tekstyne, kalbos nekeičia, todėl ji nėra nei nauda, nei kaina.
    used = bool(sum(v) or k.get("grozine") or k.get("kita") or k.get("knygos") or any(KITI_N.get(w, {}).values()) or sum(r.values()) or (MATAS_N[0] or {}).get(w))
    USE[w] = (sum(gen) / len(gen) if gen else 0.0, sum(legal) / len(legal) if legal else 0.0, used)
    return USE[w]


def docs_share(ws, reg):
    # Tas pats tekstas gali turėti kelias formas, todėl imame dažniausiai pasitaikančią formą; tai apatinė riba.
    ws = {w.lower() for w in ws}
    if not ws:
        return 0.0
    meta = [BLKT_META.get(w) or (0, 0, 0) for w in ws]
    if reg == LEGAL:
        return max((m[2] or 0 for m in meta), default=0) * 100 / BLKT_DOCS_LEGAL
    parts = [max(((m[0] or 0) - (m[2] or 0) for m in meta), default=0) * 100 / BLKT_DOCS_GENERAL]
    if KNYGOS_TOT.get("knygos"):
        parts.append(max(((KNYGOS.get(w) or {}).get("knygos") or 0 for w in ws), default=0) * 100 / KNYGOS_TOT["knygos"])
    return sum(parts) / len(parts)


def known_errors():
    # Rankinio sąrašo žodžiai yra tikros klaidos, todėl jų priėmimas yra praleista klaida, net jei kaimynų taisyklė jų neranda.
    p = os.path.join(HERE, "klaidingi.txt")
    return {w.lower() for w in read_file(p).split()} if os.path.exists(p) else set()


def measure_verdict(benefit, cost):
    # Klaidingas įspėjimas pigesnis už praleistą klaidą, todėl kaina lyginama su trečdaliu naudos; nežymi kaina viena ❌ nelemia.
    if cost >= NEZYMU_PPM and 3 * cost >= benefit:
        return "❌", "pablogėjimas"
    if benefit:
        return "✅", "pagerėjimas"
    return "⚪", "vartojamų formų pokyčio nėra"


def evidence(ov, ef, new, lost, totals, D=None):
    bad = known_errors()

    def u(w):
        return form_use(w, totals)

    g_real = [w for w in ov["g_real"] if w.lower() not in bad]
    l_real = [w for w in ov["l_real"] if w.lower() not in bad]
    hit_nb = {w: nb for w, _, nb, *_ in ov["hits"]}
    unc_nb = {w: nb for w, _, nb, *_ in ov["uncov"]}
    hits = set(hit_nb) | {w for w in new if w.lower() in bad}
    uncov = set(unc_nb) | {w for w in lost if w.lower() in bad}
    E = {"sets": {"fa_pries": set(g_real), "fa_po": set(l_real), "kl_pries": uncov, "kl_po": hits}}
    for reg, i in ((GEN, 0), (LEGAL, 1)):
        m = {k: sum(u(w)[i] for w in ws) for k, ws in E["sets"].items()}
        m["dok_pries"], m["dok_po"] = docs_share(g_real, reg), docs_share(l_real, reg)
        E[reg] = m

    def unused(ws):
        return sum(1 for w in ws if not u(w)[2]), len(ws)

    # Įrašo šeima (šaknis) yra tvarka, kai visos jos pasikeitusios formos nevartojamos ir nė viena nėra galima klaida.
    cand, chg = hits | uncov, set(new) | set(lost)
    by = collections.defaultdict(set)
    for key, ws in ef.items():
        x = (D or {}).get(key) or {}
        by[stem_of(key[1])] |= (set(ws) & chg) | set(x.get("lost_by", ())) | set(x.get("gained_by", ()))
    E["tidy"] = {st: not any(u(w)[2] or w in cand for w in ws) for st, ws in by.items()}
    # Įrašai be pasikeitusių formų kalbos nekeičia, todėl švarume ir pripūtime dalyvauja tik šaknys su pasikeitusiomis formomis.
    live = {st for st, ws in by.items() if ws}
    if live:
        E["svar"] = ("įrašai", unused({w for (k, e), ws in ef.items() if k == "-" and stem_of(e) in live for w in ws}),
                     unused({w for (k, e), ws in ef.items() if k == "+" and stem_of(e) in live for w in ws}))
    else:
        # Be įrašų (pakeistas surinkimas ar .aff) švarumą rodo pačios formos: dingusios prieš, naujos po.
        E["svar"] = ("formos", unused(set(lost)), unused(set(new)))
    (b0, b1), (a0, a1) = E["svar"][1:]
    # Kai vienoje pusėje formų nėra (vien pridėjimas), dalies pokytis nieko nesako, todėl tada lieka tik naujų formų skaičiaus riba.
    pp = (a0 / a1 - b0 / b1) * 100 if a1 and b1 else 0
    E["pp"], E["shares"] = pp, ((b0 * 100 / b1 if b1 else 0), (a0 * 100 / a1 if a1 else 0))
    E["new_unused"] = sum(1 for w in set(new) if not u(w)[2])
    E["bloat"] = E["new_unused"] > BLOAT_FORMS or pp > BLOAT_PP
    E["risk"] = sum(1 for w in hit_nb if not u(w)[2])
    E["new_n"] = len(new)
    final_verdict(E, GEN)

    def top(ws):
        return sorted(ws, key=lambda w: (-u(w)[0], w))[:5]

    nbf = {w: n for w, _, _, n in list(ov["hits"]) + list(ov["uncov"])}
    E["examples"] = {"g": top(g_real), "l": top(l_real),
                     "uncov": [(w, unc_nb[w]) for w in sorted(unc_nb, key=lambda w: (-u(w)[0], -nbf.get(w, 0), w))[:5]],
                     "hits": [(w, hit_nb[w]) for w in sorted(hit_nb, key=lambda w: (-u(w)[0], -nbf.get(w, 0), w))[:5]]}
    return E


def final_verdict(E, reg):
    # Sprendimą lemia vienas registras: bendrinė kalba, o kai visi pakeisti įrašai yra lietuviu.teise, kanceliarinė.
    m = E[reg]
    b, c = m["fa_pries"] + m["kl_pries"], m["fa_po"] + m["kl_po"]
    E["nauda"], E["kaina"], E["reg"] = b, c, reg
    pp, (sb, sa) = E["pp"], E["shares"]
    bloat = ([f"atsirado {spaced(E['new_unused'])} naujų nevartojamų formų (riba {spaced(BLOAT_FORMS)})"] if E["new_unused"] > BLOAT_FORMS else []) + \
            ([f"nevartojamų formų dalis išaugo {fppm(sb)} → {fppm(sa)} % (+{fppm(pp)} p. p., riba {BLOAT_PP})"] if pp > BLOAT_PP else [])
    E["why"] = None
    if b < NEZYMU_PPM and c < NEZYMU_PPM:
        small = f"nauda {fppm(b)} ppm ir kaina {fppm(c)} ppm mažesnės už {fppm(NEZYMU_PPM)} ppm"
        # Pripūtimas tikrinamas pirmas, nes daug naujų nevartojamų formų nusveria mažesnę nevartojamų formų dalį.
        if E["bloat"]:
            E["verdict"], E["why"] = ("⚠️", "pripūtimas"), "; ".join(bloat)
        elif -pp > BLOAT_PP:
            E["verdict"] = ("✅", "švaresnis žodynas")
            E["why"] = f"kalbos pokytis nežymus ({small}), o nevartojamų formų dalis sumažėjo {fppm(sb)} → {fppm(sa)} % (−{fppm(-pp)} p. p., riba {BLOAT_PP})"
        elif b or c:
            E["verdict"], E["why"] = ("⚪", "kalbos pokytis nežymus"), small
        else:
            E["verdict"] = ("⚪", "vartojamų formų pokyčio nėra")
        return
    v = measure_verdict(b, c)
    if v[0] == "❌":
        E["verdict"], E["why"] = v, f"kaina {fppm(c)} ppm ≥ trečdalis naudos ({fppm(b)} ppm / 3 = {fppm(b / 3)} ppm)"
    elif E["bloat"]:
        E["verdict"], E["why"] = ("⚠️", "pripūtimas"), "; ".join(bloat)
    else:
        E["verdict"] = v


def row_measures(E, gained, lost_, reg, totals):
    # Įrašo pokytis matuojamas tomis pačiomis aibėmis kaip bendras, todėl įrašų sumos sutampa su santrauka.
    s, i = E["sets"], (0 if reg == GEN else 1)

    def p(ws, key):
        return sum(form_use(w, totals)[i] for w in set(ws) if w in s[key])

    fa_b, fa_c, kl_b, kl_c = p(gained, "fa_pries"), p(lost_, "fa_po"), p(lost_, "kl_pries"), p(gained, "kl_po")
    return {"fa": fa_c - fa_b, "kl": kl_c - kl_b, "nauda": fa_b + kl_b, "kaina": fa_c + kl_c, "dok": docs_share(set(gained) | set(lost_), reg)}


def delta_cell(x, unit=""):
    # Mažėjantys klaidingi įspėjimai ir praleistos klaidos gerina žodyną, todėl neigiamas pokytis yra „geriau“.
    if abs(x) < 1e-12:
        return "0"
    return valued(1 if x < 0 else -1, f"{'−' if x < 0 else '+'}{fppm(abs(x))}{unit}")


def share_cell(p, bent="bent "):
    if not p:
        return "0 %"
    return "< 0,001 %" if p < 0.001 else f"{bent}{fppm(p, 2)} %"


def evidence_lines(E):
    icon, word = E["verdict"]
    b, c = E["nauda"], E["kaina"]
    if c:
        q = b / c
        ratio = "> 1000" if q > 1000 else (f"{q:.0f}" if q >= 10 else f"{q:.1f}".replace(".", ","))
        money = f"nauda {fppm(b)} ppm, kaina {fppm(c)} ppm ({ratio} : 1)"
    else:
        money = f"nauda {fppm(b)} ppm, kainos nėra"
    L = [f"{colored(icon.replace(chr(0xFE0F), '') + ' ' + word, icon)} · {money}", ""]
    # Skaitytojas turi matyti, kuri taisyklė ir kokie skaičiai lėmė sprendimą, kad galėtų jį patikrinti.
    if E.get("why"):
        L += [f"Kodėl: {E['why']}.", ""]
    keys = ("fa_pries", "fa_po", "dok_pries", "dok_po", "kl_pries", "kl_po")
    zero = {reg: not any(E[reg][k] for k in keys) for reg in (GEN, LEGAL)}
    if all(zero.values()):
        # Nulių lentelės nieko nesako, todėl vietoje jų rašome vieną eilutę.
        L += ["Klaidingi įspėjimai ir praleistos klaidos nesikeičia nei bendrinėje, nei kanceliarinėje kalboje (0 ppm).", ""]
    def delta(reg, k):
        return E[reg][k + "_po"] - E[reg][k + "_pries"]

    # Kanceliarinė lentelė atvira tik tada, kai ji lemia sprendimą arba rodo priešingą kryptį; kitaip ji tik detalė.
    # Nežymus skirtumas nėra priešinga kryptis, o vien kanceliarinės kalbos pokytis be bendrinės yra svarbus, todėl tada lentelė atvira.
    legal_open = E["reg"] == LEGAL or (zero[GEN] and not zero[LEGAL]) or any(
        delta(GEN, k) * delta(LEGAL, k) < 0 and min(abs(delta(GEN, k)), abs(delta(LEGAL, k))) >= NEZYMU_PPM for k in ("fa", "kl"))
    for reg in (GEN, LEGAL):
        m = E[reg]
        if all(zero.values()):
            break
        if reg == GEN:
            note = " (tik rodoma)" if E["reg"] == LEGAL else ""
        elif E["reg"] == LEGAL:
            note = " (lemia sprendimą)"
        else:
            note = " (kryptis kitokia nei bendrinėje)" if legal_open else ""
        tab = [f"| {REG_NAMES[reg]}{note} | Prieš | Po | Pokytis |", "|---|--:|--:|--:|",
               f"| Klaidingi įspėjimai | {fppm(m['fa_pries'])} ppm | {fppm(m['fa_po'])} ppm | {delta_cell(delta(reg, 'fa'), ' ppm')} |",
               f"| dokumentų su jais | {share_cell(m['dok_pries'])} | {share_cell(m['dok_po'])} | |",
               f"| Praleistos klaidos | {fppm(m['kl_pries'])} ppm | {fppm(m['kl_po'])} ppm | {delta_cell(delta(reg, 'kl'), ' ppm')} |", ""]
        L += tab if reg == GEN or legal_open else ["<details><summary>Kanceliarinė kalba</summary>", ""] + tab + ["</details>", ""]
    kind, (b0, b1), (a0, a1) = E["svar"]

    def pc(n, t):
        return f"{fppm(n * 100 / t)} %" if t else "–"

    if kind == "įrašai" and not b1:
        L.append(f"Švarumas: naujų įrašų formų nevartojama {pc(a0, a1)} ({spaced(a0)} iš {spaced(a1)} formų).")
    elif kind == "įrašai" and not a1:
        L.append(f"Švarumas: pašalintų įrašų formų nevartojama {pc(b0, b1)} ({spaced(b0)} iš {spaced(b1)} formų).")
    elif kind == "įrašai":
        dn = a0 - b0
        L.append(f"Švarumas: pakeistų įrašų formų nevartojama {pc(b0, b1)} → {pc(a0, a1)} ({'+' if dn >= 0 else '−'}{spaced(abs(dn))} {kiek(abs(dn), 'forma', 'formos', 'formų')}).")
    elif not b1 and not a1:
        L.append("Švarumas: priimamos formos nesikeitė.")
    else:
        parts = ([f"dingusių {pc(b0, b1)} ({spaced(b0)} iš {spaced(b1)})"] if b1 else []) + ([f"naujų {pc(a0, a1)} ({spaced(a0)} iš {spaced(a1)})"] if a1 else [])
        L.append(f"Švarumas (įrašai nevertinti, todėl pagal formas): nevartojama {', '.join(parts)}.")
    if E.get("size_line"):
        L.append(E["size_line"])
    if E["risk"]:
        n = E["risk"]
        what = kiek(n, "nauja nevartojama forma panaši", "naujos nevartojamos formos panašios", "naujų nevartojamų formų panašios")
        L.append(f"Rizika: {spaced(n)} {what} į dažnų žodžių klaidas ({fppm(n * 100 / max(E['new_n'], 1), 2)} % naujų formų).")
    k, m_ = E.get("tidy_n") or (0, 0)
    if k:
        L.append(f"Tvarka be kalbos pokyčio: ⚪ {k} iš {m_} {kiek(m_, 'įrašo', 'įrašų', 'įrašų')}.")
    L.append("ppm – pavartojimai milijonui žodžių; formos, kurių nėra nė viename tekstyne, yra 0 ppm. Matai paaiškinti skiltyje *Kriterijai*.")
    ex = E["examples"]
    parts = []
    if ex["g"]:
        parts.append("nebepabraukiami: " + ", ".join(ex["g"]))
    if ex["l"]:
        parts.append("pradeda pabraukti: " + ", ".join(ex["l"]))
    if ex["uncov"]:
        parts.append("atidengtos klaidos: " + ", ".join(f"*{w}* → *{nb}*" for w, nb in ex["uncov"]))
    if ex["hits"]:
        parts.append("gali paslėpti: " + ", ".join(f"*{w}* → *{nb}*" for w, nb in ex["hits"]))
    return L, ("Pavyzdžiai: " + "; ".join(parts) + ".") if parts else None


def dic_flags(prefix):
    # Surinkto žodyno šaknis su žymomis rodome tokią, kokią ją mato Hunspell, nes sutrauka.py keičia šaltinio įrašus.
    out = collections.defaultdict(set)
    with open(prefix + ".dic", encoding="utf-8", errors="replace") as f:
        next(f, None)
        for line in f:
            w, _, fl = line.strip().partition("/")
            if w:
                out[w].add(f"{w}/{fl}" if fl else w)
    return out


def other_entries(a, kind, ws):
    # Kitų įrašų formas susiejame su šaltinio įrašais per žodyno šaknis, kad žmogus matytų, kurie įrašai pasikeitė.
    roots = (getattr(a, "roots", None) or {}).get(kind, {})
    dicfl = (getattr(a, "dicfl", None) or {}).get(kind, {})
    srcent = (getattr(a, "srcent", None) or {}).get(kind, {})
    n = collections.Counter()
    for w in ws:
        for r in roots.get(w, ()):
            for e in dicfl.get(r, {r}):
                for s in srcent.get(e.split("/")[0], []):
                    n[s] += 1
    lines = (getattr(a, "srclines", None) or {}).get(kind, {})
    out = []
    # Tas pats įrašas gali būti keliuose failuose, todėl tada prie jo rašome failą.
    many = collections.Counter(s.split(": ", 1)[1] for s in n)
    for s, _ in n.most_common():
        fn, e = s.split(": ", 1)
        i = next((i for f, i, x in lines.get(e.split("/")[0], []) if f == fn and x == e), None)
        url = entry_url(a, kind, fn, i) if i else None
        txt = f"[`{e}`]({url})" if url else f"`{e}`"
        out.append(txt + (f" ({fn.split('.', 1)[-1]})" if many[e] > 1 else ""))
    return out


def source_entries(root=ROOT):
    out = collections.defaultdict(list)
    for fn in DICTS:
        p = os.path.join(root, fn)
        if os.path.exists(p):
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    e = line.split("#")[0].strip()
                    if e:
                        out[e.split("/")[0]].append(f"{fn}: {e}")
    return out


def overall_rows(d, freq, roots=None, dicfl=None, srcent=None):
    # Formas sugrupuojame pagal šaknį, nes žmogus taiso įrašus su žymomis, o ne atskiras formas.
    roots, dicfl, srcent = roots or {}, dicfl or {}, srcent or {}
    hit = {w: nb for w, _, nb, _ in d["hits"]}

    def root_of(kind, w):
        rs = sorted(roots.get(kind, {}).get(w, ()))
        return " ".join(sorted({e for r in rs for e in dicfl.get(kind, {}).get(r, {r})})) or "?"

    groups = collections.defaultdict(lambda: {"+": [], "-": [], "real+": 0, "real-": 0, "err-": 0, "kinds": set()})
    rows = [["kryptis", "grupė", "forma", "šaknis", "BLKT", "MATAS", "Semantika", "DLKŽ6", "gali paslėpti"]]
    for kind, grp, ws in (("+", "tikra", d["g_real"]), ("+", "nepatvirtinta", d["g_other"]), ("-", "tikra", d["l_real"]), ("-", "nežinoma", d["l_err"])):
        for w in sorted(ws, key=lambda w: (-freq.get(w.lower(), 0), w)):
            s = d["src"][w]

            def yn(k, s=s):
                return ("taip" if s[k] else "ne") if d["has"][k] else ""
            r = root_of(kind, w)
            rows.append([kind, grp, w, r, freq.get(w.lower(), 0), yn("matas"), yn("sem"), yn("dml6"), hit.get(w, "")])
            g = groups[r]
            g["kinds"].add(kind)
            g[kind].append(w)
            if grp == "tikra":
                g["real" + kind] += freq.get(w.lower(), 0)
            elif kind == "-":
                g["err-"] += freq.get(w.lower(), 0)
    head = [["šaknis", "šaltinio įrašai", "atsirado formų", "dingo formų", "BLKT naujų tikrų", "BLKT dingusių tikrų", "BLKT dingusių nežinomų", "pavyzdžiai +", "pavyzdžiai −"]]

    def srt(ws):
        return ", ".join(sorted(ws, key=lambda w: (-freq.get(w.lower(), 0), w))[:6])

    body = []
    for r, g in groups.items():
        stems_ = {x.split("/")[0] for x in r.split()}
        src = "; ".join(dict.fromkeys(e for k in sorted(g["kinds"]) for s in sorted(stems_) for e in srcent.get(k, {}).get(s, [])))
        body.append([r, src, len(g["+"]), len(g["-"]), g["real+"], g["real-"], g["err-"], srt(g["+"]), srt(g["-"])])
    body.sort(key=lambda x: -(x[4] + x[5] + x[6]))
    return rows, head + body


BLKT_TOTAL = [0]
DLKT_N = collections.Counter()
DLKT_LOADED = [False]
KITI_N = collections.defaultdict(collections.Counter)
FREQ, MATAS_N, TYPES_REF, GEN_TOTAL = [None], [None], [{}], [0]
# MATAS v3 žodžių skaičius (lithuanian-corpora-ci-forms kortelė).
MATAS_WORDS = 1647371
# Nepriklausomi tekstynai; DLKT, MATAS ir Semantika susiję (bendri tekstai ir anotacija), todėl jie kartu yra vienas šaltinis.
GROUP = "DLKT"


def blkt_general(w):
    # Nepriklausomas BLKT šaltinis yra bendrinė kalba, todėl teisės ir kanceliarijos pavartojimų neskaičiuojame.
    v = TYPES_REF[0].get(w)
    if v:
        return sum(v[i] for i in GENERAL)
    return FREQ[0].get(w, 0) if FREQ[0] is not None and not TYPES_REF[0] else 0


def form_sources(w, sem_ok):
    # Formos lygmeniu užtenka vieno pavartojimo kiekviename tekstyne, nes tekstynų sutapimas jau yra įrodymas.
    w = w.lower()
    s = set()
    if blkt_general(w):
        s.add("BLKT")
    k = KNYGOS.get(w)
    if k and k.get("leidykla_kiekis"):
        s.add("knygos")
    for name in ("KLASIUS", "LKI"):
        if KITI_N.get(w, {}).get(name, 0):
            s.add(name)
    if DLKT_N.get(w) or (MATAS_N[0] is not None and MATAS_N[0].get(w)) or sem_ok:
        s.add(GROUP)
    return s


def known_flags(a, w):
    # Semantikos ir DLKŽ6 atsakymą turime tik patikrintoms formoms; kitoms jų nepriskiriame.
    chk = getattr(a, "checked", None)
    if chk is not None and w not in chk:
        return False, False
    sr, dr = getattr(a, "sem_rej", None), getattr(a, "dml_rej", None)
    return (sr is not None and w not in sr), (dr is not None and w not in dr)


def real_min(words):
    # Viename tekstyne forma tikra, kai ji nėra labai reta (≥ 0,01 ppm), bet ne mažiau nei 2 pavartojimai.
    return max(SMALL_MIN, math.ceil(PPM_RARE * words / 1e6)) if words else SMALL_MIN


def strong_single(w):
    # Vienas tekstynas patvirtina formą, kai ji ten nėra labai reta ir kartojasi keliuose tekstuose; viena vieta gali būti OCR ar rinkimo klaida.
    w = w.lower()
    docs = (BLKT_META.get(w) or (None, None))[0] or 0
    if blkt_general(w) >= real_min(GEN_TOTAL[0]) and docs >= 2:
        return True
    k = KNYGOS.get(w)
    kt = (KNYGOS_TOT.get("grozine_zodziai") or 0) + (KNYGOS_TOT.get("kita_zodziai") or 0)
    if k and (k.get("leidykla_kiekis") or 0) >= real_min(kt) and (k.get("leidykla_knygos") or 0) >= 2:
        return True
    # DLKT neturi tekstų skaičiaus, todėl du pavartojimai gali būti tas pats tekstas; jam paliekame 10.
    return DLKT_N.get(w, 0) >= SOURCE_MIN or (MATAS_N[0] is not None and MATAS_N[0].get(w, 0) >= real_min(MATAS_WORDS))


def is_real(w, sem_ok, dml_ok):
    # Tikra forma: ją priima DLKŽ6, ji yra ≥ 2 nepriklausomuose tekstynuose arba viename tekstyne kartojasi keliuose tekstuose.
    return bool(dml_ok) or len(form_sources(w, sem_ok)) >= 2 or strong_single(w)


def entry_sources(cw, sem_share):
    # Įrašo šaltinis skaičiuojamas, kai pasikeitusių formų suma pasiekia ribą: dideliuose tekstynuose 10, mažuose 2.
    lw = {x.lower() for x in cw}
    out = []
    # BLKT šaltiniu laikome tik bendrinę kalbą, nes teisės ir kanceliarijos tekstai rodo srities žodį.
    if sum(sum(v[i] for i in GENERAL) for v in (TYPES_REF[0].get(w) for w in lw) if v) >= SOURCE_MIN:
        out.append("BLKT")
    if sum((KNYGOS.get(w) or {}).get("leidykla_kiekis") or 0 for w in lw) >= SOURCE_MIN:
        out.append("knygos")
    for name in ("KLASIUS", "LKI"):
        if sum(KITI_N.get(w, {}).get(name, 0) for w in lw) >= SMALL_MIN:
            out.append(name)
    mt = sum(MATAS_N[0].get(w, 0) for w in lw) if MATAS_N[0] is not None else 0
    if sum(DLKT_N.get(w, 0) for w in lw) >= SOURCE_MIN or mt >= SMALL_MIN or sem_share:
        out.append(GROUP)
    return out
# DLKT 2025 žodžių skaičius (lithuanian-corpora-ci-forms kortelė); bendram pokyčiui jis yra vienas iš trijų didelių tekstynų.
DLKT_WORDS = 133912379
# Bendro pokyčio svoris: formos ppm vidurkis trijuose dideliuose tekstynuose, išreikštas BLKT pavartojimais.
WEIGHT = {}


def build_weight(words, types, totals):
    gen = sum(totals[i] for i in GENERAL) if totals else 0
    kt = (KNYGOS_TOT.get("grozine_zodziai") or 0) + (KNYGOS_TOT.get("kita_zodziai") or 0)
    if not gen or not kt or not DLKT_LOADED[0] or not BLKT_TOTAL[0]:
        return
    for w in {x.lower() for x in words}:
        v = types.get(w) if types else None
        b = sum(v[i] for i in GENERAL) * 1e6 / gen if v else 0
        k = KNYGOS.get(w)
        q = ((k["grozine"] or 0) + (k["kita"] or 0)) * 1e6 / kt if k else 0
        dl = DLKT_N.get(w, 0) * 1e6 / DLKT_WORDS
        WEIGHT[w] = (b + q + dl) / 3 * BLKT_TOTAL[0] / 1e6


def extend_weight(a, words, totals):
    # Dažnų kaimynų tekstynų dažniai neįkelti iš anksto, todėl juos skaitome tik rodomoms eilutėms.
    want = {w.lower() for w in words} - set(WEIGHT)
    if not want or not WEIGHT:
        return
    load_knygos(getattr(a, "knygos", None), want)
    load_kiti(getattr(a, "kiti_path", None), want)
    types = {}
    if a.blkt and a.blkt.endswith(".parquet"):
        import pyarrow.compute as pc
        import pyarrow.parquet as pq
        cols = ["kanceliarija" if x == "dok" else x for x in TYPES]
        tb = pq.read_table(a.blkt, columns=["forma_maz"] + cols)
        tb = tb.filter(pc.is_in(tb.column("forma_maz"), value_set=pa_array(sorted(want))))
        for r in tb.to_pylist():
            types[r["forma_maz"]] = [r[c] or 0 for c in cols]
    build_weight(want, types, totals)


def wt(w, freq):
    return WEIGHT.get(w.lower(), 0) if WEIGHT else freq.get(w.lower(), 0)


def rel(x):
    # Nauda ir kaina rodomos santykiniu dydžiu (ppm), kad nepriklausytų nuo tekstyno dydžio.
    if x is None:
        return ""
    return fppm(x * 1e6 / BLKT_TOTAL[0]) if BLKT_TOTAL[0] and x else str(x)


def overall_lines(d, freq, run_url=None, roots_link=None):
    def f(w):
        return freq.get(w.lower(), 0)

    def ex(ws):
        return ", ".join(sorted(ws, key=lambda w: (-wt(w, freq), w))[:8])

    def s(ws):
        return round(sum(wt(w, freq) for w in ws))

    def cell(v, value):
        return valued(v, str(value))

    def n(k):
        # Kai dalis formų netikrinta, skaičius apytikris, todėl žymimas ~.
        return ("~" if d.get("est") else "") + spaced(d["cnt"][k])

    # Eilutė rodo kainą, nes ji lemia sprendimą: dingusi tikra forma kainuoja bent vieną pavartojimą.
    lr_cost = d["cost"] - d["hide"]
    # Nuoroda veda į šaknų CSV, nes dingusias tikras formas žmogus tikrina pagal įrašus su žymomis.
    lost_label = f"[dingo tikrų žodžių formų]({roots_link})" if roots_link else "dingo tikrų žodžių formų"
    # Formų lentelė yra santraukos detalės, todėl ji suskleista.
    L = ["<details><summary>Formų pokyčiai</summary>", "",
         ("Dažnis yra formų ppm (paminėjimai milijonui žodžių) vidurkis šaltiniuose." if WEIGHT else "Dažnis yra pavartojimai milijonui BLKT žodžių (ppm)."), "",
         "| Pokytis | Formų | Dažnis, ppm | Pavyzdžiai |", "|---|---|---|---|",
         f"| ➕ atsirado tikrų žodžių formų | {n('g_real')} | {cell(1 if s(d['g_real']) else 0, rel(s(d['g_real'])))} | {ex(d['g_real'])} |",
         f"| ➕ atsirado nepatvirtintų formų (netenkina tikros formos sąlygų) | {n('g_other')} | {rel(s(d['g_other']))} | {ex(d['g_other'])} |",
         f"| ➖ {lost_label} | {n('l_real')} | {cell(-1 if lr_cost else 0, ('~' if d.get('est') else '') + rel(lr_cost))} | {ex(d['l_real'])} |",
         f"| ➖ dingo nepatvirtintų formų (dažniausiai klaidos) | {n('l_err')} | {cell(1 if s(d['l_err_plain']) else 0, rel(s(d['l_err_plain'])))} | {ex(d['l_err'])} |"]
    if d["uncov"]:
        ux = ", ".join(f"*{w}* → *{nb}*" for w, _, nb, _ in sorted(d["uncov"], key=lambda x: -x[3])[:6])
        L.append(f"| ✅ dingusios formos slėpė klaidą (dabar ji matoma) | {spaced(len(d['uncov']))} | {cell(1, rel(d['uncover']))} | {ux} |")
    if d["hits"]:
        hx = ", ".join(f"*{w}* → *{nb}*" for w, _, nb, _ in sorted(d["hits"], key=lambda x: -x[3])[:6])
        approx = "" if d["scale"] <= 1 else "~"
        L.append(f"| ⚠️ naujos formos gali paslėpti klaidą | {approx}{spaced(d['hide_n'])} | {cell(-1 if d['hide'] else 0, approx + rel(d['hide']))} | {hx} |")
    L += ["", f"{GOOD}: pokytis gerina žodyną, {WORSE}: blogina, be žodžio: verdikto nelemia. *~*: apytikriai, pagal atsitiktinę imtį.", "", "</details>", ""]
    L += size_lines(d.get("size"))
    return L


def size_rows(sz):
    # Ta pati apvalinimo tvarka tinka lentelei ir santraukos eilutei, kad jų skaičiai sutaptų.
    def dec(x, n):
        return f"{x:,.{n}f}".replace(",", " ").replace(".", ",")

    def pct(a, b):
        # Maži pokyčiai rodomi dviem skaitmenimis po kablelio, kad +0,04 % nevirstų +0 %.
        if not a:
            return ""
        p = abs(b - a) * 100 / a
        if p and p < 0.005:
            return "≈0 %"
        return f"{'+' if b >= a else '−'}{dec(p, 0 if p >= 1 or p == 0 else 2)} %"

    rows = [("Formos", 1, 0, "forms"), ("Žodyno eilutės (.dic)", 1, 0, "roots"),
            (".dic failas, MB", 1e6, 2, "dic"), ("Hunspell atmintis, MB", 1e6, 1, "mem")]
    for name, div, n, k in rows:
        b, h = (sz or {}).get(k) or (None, None)
        if b is None or h is None:
            continue
        # Pokytis skaičiuojamas iš rodomų suapvalintų reikšmių, kad lentelė sutaptų (ne 14,7 → 14,6 ir −0,0).
        rb, rh = round(b / div, n), round(h / div, n)
        # Atmintis tarp paleidimų svyruoja 14,4–14,6 MB net be .dic pokyčio, todėl ją rodome tik pasikeitus daugiau nei 1 %.
        if k == "mem" and abs(h - b) * 100 <= b:
            continue
        yield k, name, dec(rb, n), dec(rh, n), f"{'+' if rh >= rb else '−'}{dec(abs(rh - rb), n)}", (pct(rb, rh) if div != 1 else pct(b, h))


def size_lines(sz):
    if not sz:
        return []
    L = ["#### 📦 Žodyno dydis", "", "| | Prieš | Po | Pokytis | Pokytis % |", "|---|--:|--:|--:|--:|"]
    for _k, name, rb, rh, d, p in size_rows(sz):
        L.append(f"| {name} | {rb} | {rh} | {d} | {p} |")
    return L + [""]


def size_summary(sz):
    # Kai formos nesikeičia, pakeitimo nauda yra mažesnis žodynas, todėl dydžio pokytį rodome santraukoje.
    names = {"roots": (".dic eilučių", ""), "dic": (".dic failas", " MB"), "mem": ("Hunspell atmintis", " MB")}
    parts = []
    for k, _name, _rb, _rh, d, p in size_rows(sz):
        # Nulinis pokytis po apvalinimo (ir atminties triukšmas ≈0) nieko nesako, todėl jo nerašome.
        if k not in names or d == "≈0" or not d.strip("+−0,"):
            continue
        parts.append(f"{names[k][0]} {d}{names[k][1]}" + (f" ({p})" if p else ""))
    return "Žodyno dydis: " + ", ".join(parts) + "." if parts else None


def risk_ratio(d):
    return max(hide_cost(d), d.get("lost_blkt", 0)) / ((d["blkt"] or 0) + 1)


def report(a, add, rem, new, lost, ef, freq, matas, sem, types=None, totals=None, dml=None, vlkk=None):
    # Žymė leidžia komentarų workflow rasti ir atnaujinti būtent šį komentarą.
    L = ["<!-- ispell-lt-ataskaita -->", "## Žodyno pakeitimų ataskaita", ""]
    src = ["[BLKT dažniai](https://huggingface.co/datasets/andriusval/blkt-word-frequencies)" if freq is not None else "BLKT dažnių nėra",
           "[MATAS v3](https://huggingface.co/datasets/andriusval/matas-v3)" if matas is not None else "MATAS nėra"]
    if sem is not None:
        src.append("[Semantika 1.0.70](https://github.com/UnicodeMan/hunspell-lt)")
    if dml is not None:
        src.append("[DLKŽ6 žodynas (DML6)](https://huggingface.co/datasets/andriusval/dml6-hunspell)")
    if vlkk is not None:
        src.append("[VLKK neteiktini žodžiai](https://huggingface.co/datasets/andriusval/vlkk-language-errors)")
    blkt_total = sum(totals) if totals else 0
    BLKT_TOTAL[0] = blkt_total
    build_weight(set(new) | set(lost) | {w for ws in ef.values() for w in ws}, types, totals)
    if KNYGOS_TOT:
        src.append("[dažniai knygose](https://huggingface.co/datasets/andriusval/lithuanian-corpora-ci-forms)")

    def bppm(x):
        # BLKT dydis 4 mlrd. žodžių, todėl absoliutus skaičius be dydžio nieko nesako; rodome ppm.
        if x is None:
            return ""
        return fppm(x * 1e6 / blkt_total) if blkt_total and x else str(x)

    budget = {"n": getattr(a, "risk_limit", RISK_LIMIT), "until": time.time() + getattr(a, "risk_seconds", RISK_SECONDS), "cut": False}
    # Paieškos riba bendra, todėl mažus įrašus tikriname pirmus: didelės veiksmažodžių šeimos neturi suvalgyti visos ribos.
    D = {k: facts(k, ws, new, lost, freq, matas, sem, types, totals, dml, budget, vlkk, getattr(a, "kiti", None)) for k, ws in sorted(ef.items(), key=lambda kv: len(kv[1]))}
    blame(D, ef, lost, freq)
    pr = pairs([e for s, e in D if s == "+"], [e for s, e in D if s == "-"])
    paired = {("-", r) for r, x in pr} | {("+", x) for r, x in pr}
    flag_pairs = [(r, x) for r, x in pr if stem_of(r) == stem_of(x)]
    partner = {("-", r): ("+", x) for r, x in flag_pairs}
    partner.update({("+", x): ("+", x) for r, x in flag_pairs})
    credit(D, ef, new, partner)
    sem_rej, dml_rej = getattr(a, "sem_rej", None), getattr(a, "dml_rej", None)
    lines = getattr(a, "lines", {}) or {}
    pr_url = getattr(a, "pr_url", None)
    # Santrauka rodoma ir be formų pokyčio, nes tada sprendimas yra ⚪, o įrašai be pasikeitusių formų yra tvarka.
    ov = overall(new, lost, freq, matas, sem_rej, dml_rej, getattr(a, "checked", None), getattr(a, "hmap", None))
    E = evidence(ov, ef, new, lost, totals, D) if ov else None
    if ov:
        ov["size"] = getattr(a, "size", None)
    newset, lostset = set(new), set(lost)

    def teise(sign, e):
        p = lines.get((sign, e))
        return bool(p) and os.path.basename(p[0]) == TEISE

    def measures(gained, lost_, legal=False):
        if E is None:
            return {"fa": 0, "kl": 0, "nauda": 0, "kaina": 0, "dok": 0}
        return row_measures(E, gained, lost_, LEGAL if legal else GEN, totals)

    def url(sign, e):
        # Nuoroda veda į įrašo eilutę PR skiltyje „Files changed“, kad žmogus iškart matytų ir taisytų žymes.
        p = lines.get((sign, e))
        if not pr_url or not p:
            return None
        h = hashlib.sha256(p[0].encode("utf-8")).hexdigest()
        return f"{pr_url}/files#diff-{h}{'R' if sign == '+' else 'L'}{p[1]}"

    def box(sign, e):
        # GitHub nuorodos tekste formulių neatvaizduoja, todėl spalvotas tik ženklas, o nuoroda apima visą įrašą.
        u = url(sign, e)
        return f"[`{e}`]({u})" if u else f"`{e}`"

    def link(sign, e):
        c, s = ("green", "+") if sign == "+" else ("red", "−")
        return f"$\\color{{{c}}}{{\\text{{{s}}}}}$ " + box(sign, e)

    rows = []
    flag_rows = []
    for r, x in pr:
        old, nw = D[("-", r)], D[("+", x)]
        fd = flags_facts(old, nw, new, lost, freq, matas, sem_rej, dml_rej, getattr(a, "checked", None), getattr(a, "hmap", None)) if (r, x) in flag_pairs else None
        if fd is not None:
            fd["m"] = measures(fd["g"], fd["l"], teise("+", x))
            v = verdict_flags(fd["m"])
            flag_rows.append(fd)
            # BLKT langelis spalvina naudą ir kainą atskirai, todėl bendro balso šiai eilutei nededame.
            rows.append((v, f"{box('-', r)} → {box('+', x)}", fd, None, "", {"blkt": 0, "matas": 0, "sem": 0, "dml6": 0}, x, ("ž", r)))
            continue
        if old["changed"] and not nw["changed"]:
            # Naujas įrašas tik atima formas, todėl skiltys rodo dingusias formas kaip pašalinimo eilutėje.
            rows.append((verdict_pair(old, nw), f"{box('-', r)} → {box('+', x)}", old, None, hidden(old, nw), signals("-", old), x, ("~", r)))
            continue
        rows.append((verdict_pair(old, nw, "/" not in r and r == x.replace("/", "", 1)), f"{box('-', r)} → {box('+', x)}", nw, old, hidden(old, nw), signals("~", nw, old), x, ("~", r)))
    for k, dk in D.items():
        if k in paired:
            continue
        if k[0] == "+":
            v = verdict_add(dk)
            alt = zymos_better(a, k[1])
            if alt and v[0] == "✅":
                txt, _, note = alt.partition(" (")
                v = ("⚠️", "patikrinti", "siūloma kita žyma", f"`{txt}`" + (f" ({note}" if note else ""))
            rows.append((v, link('+', k[1]), dk, None, hidden(None, dk), signals("+", dk), k[1], ("+", k[1])))
        else:
            rows.append((verdict_rem(dk), link('-', k[1]), dk, None, hidden(dk, None), signals("-", dk), k[1], ("-", k[1])))
    fam = getattr(a, "zymos_fam", None) or {}
    # Dublis nieko nekeičia, todėl jo atmetimas šeimos nesuardo; kitas atmestas įrašas palieka nepilną paradigmą.
    dropped = {fam[x[6]] for x in rows if x[7][0] == "+" and x[0][0] == "❌" and x[0][2] != "nieko nekeičia" and x[6] in fam}
    for i, x in enumerate(rows):
        if x[7][0] == "+" and x[0][0] != "❌" and fam.get(x[6]) in dropped:
            rows[i] = (("⚠️", "patikrinti", "šeimos įrašas atmestas", f"`{fam[x[6]]}`"),) + x[1:]
    # Tvarkos įrašai kalbos nekeičia, todėl jų nereikia tikrinti; ❌ lieka, nes jį lemia kitas kriterijus (dublis, DLKŽ žodis).
    tidy = (E or {}).get("tidy") or {}
    for i, x in enumerate(rows):
        # Taisymo pora keičia dvi šaknis, todėl tvarka ji tik tada, kai tvarka abi.
        st = {stem_of(x[6])} | ({stem_of(x[7][1])} if x[7][0] in ("~", "ž") else set())
        if x[0][0] != "❌" and all(tidy.get(s) for s in st):
            rows[i] = (("⚪", "tvarka", "tvarka, kalbos pokyčio nėra", ""),) + x[1:]
    RM = {}
    in_teise = []
    for x in rows:
        kind, first = x[7]
        lg = teise("-" if kind == "-" else "+", first if kind in "+-" else x[6])
        in_teise.append(lg)
        if kind == "ž":
            RM[x[7]] = x[2]["m"]
        elif kind == "+":
            dk = D[("+", first)]
            RM[x[7]] = measures([w for w in dk["forms"] if w in newset], dk.get("lost_by", []), lg)
        elif kind == "-":
            RM[x[7]] = measures([], [w for w in D[("-", first)]["forms"] if w in lostset], lg)
        else:
            o, nw = D[("-", first)], D[("+", x[6])]
            RM[x[7]] = measures([w for w in nw["forms"] if w in newset], [w for w in o["forms"] if w in lostset] + nw.get("lost_by", []), lg)
    if E:
        if in_teise and all(in_teise):
            final_verdict(E, LEGAL)
        sz0 = ov["size"] or {}
        # Kriterijus: .dic failas ir atmintis per leidimą auga ne daugiau nei 10 %, todėl didesnį augimą tikrina žmogus.
        grow = [k for k in ("dic", "mem") if sz0.get(k) and sz0[k][0] and (sz0[k][1] - sz0[k][0]) * 100 > SIZE_LIMIT_PCT * sz0[k][0]]
        if grow and E["verdict"][0] in ("✅", "⚪"):
            E["verdict"] = ("⚠️", f"dydis auga daugiau nei {SIZE_LIMIT_PCT} %")
            names = {"dic": ".dic failas", "mem": "Hunspell atmintis"}
            size_why = "; ".join(f"{names[k]} išaugo {fppm((sz0[k][1] - sz0[k][0]) * 100 / sz0[k][0])} % (riba {SIZE_LIMIT_PCT} %)" for k in grow)
            # Ankstesnė priežastis (pvz., nežymus kalbos pokytis) lieka, kad skaitytojas matytų visą sprendimo kelią.
            E["why"] = "; ".join(x for x in (E.get("why"), size_why) if x)
    order = {"❌": 0, "⚠️": 1, "✅": 2, "⚪": 3}
    # Rizikingiausi įrašai eina pirmi, nes netilpusi lentelės dalis komentare nerodoma.
    rows.sort(key=lambda x: (order[x[0][0]], -risk_ratio(x[2]), -(x[2]["blkt"] or 0)))
    a.csv_rows = [["veiksmas", "įrašas", "naujas įrašas", "sprendimas", "priežastis", "slepia", "atidengia", "formų", "BLKT", "BLKT buvo", "MATAS", "Semantika", "DLKŽ6", "DLKŽ6 šaknis", "kaina",
                   "bendrinė ppm", "dokumentuose", "šaltinių", "VLKK"]]
    for (_icon, word, label, _extra), _what, d, old, _hid, _sg, entry, (kind, first) in rows:
        # Taisymo eilutė be senojo įrašo yra tik formų pašalinimas, todėl jos formos atidengia klaidas.
        c, g = hid_counts(old, d) if kind == "~" and old else (hid_counts(None, d) if kind == "+" else hid_counts(d, None))
        a.csv_rows.append([kind, first, entry if kind in ("~", "ž") else "", word, label, c, g, d["n"], d["blkt"], old["blkt"] if old else "",
                           d["matas"], d["sem"], d["dml6"], d["dml6_stem"], d["flags"]["cost"] if d.get("flags") else "",
                           f"{d['ppm']:.4g}" if d.get("ppm") is not None else "", d.get("dok", ""), d.get("sources", ""), vlkk_text(d)])
    a.full_md, table, head_len, shown = None, [], 0, 0
    more_at, more_rows = None, []
    cnt = collections.Counter(r[0][0] for r in rows)
    _, a.root_rows = overall_rows(ov, freq, getattr(a, "roots", None), getattr(a, "dicfl", None), getattr(a, "srcent", None)) if ov else (None, None)
    ex_line = None
    # Santrauka PR aprašymui: tas pats sprendimas ir matai kaip komentaro viršuje, be įrašų lentelių.
    a.santrauka_md = "Priimamų formų aibė nepasikeitė."
    if E:
        E["tidy_n"] = (cnt["⚪"], len(rows))
        sz1 = ov.get("size") or {}
        if not new and not lost and any(sz1.get(k) and sz1[k][0] != sz1[k][1] for k in ("roots", "dic")):
            E["size_line"] = size_summary(sz1)
        top, ex_line = evidence_lines(E)
        L += top + [""]
        a.santrauka_md = "\n".join(top + ([ex_line] if ex_line else []))
    elif new or lost:
        # Be dažnių ar žodynų matų apskaičiuoti negalima, bet formos pasikeitė, todėl to nerašome kaip „nepasikeitė“.
        a.santrauka_md = "Priimamų formų aibė pasikeitė, bet matų nėra: trūksta BLKT dažnių arba MATAS, Semantikos ir DLKŽ6 duomenų."
        L += [a.santrauka_md, ""]
    if rows:
        tv = f" · ⚪ tvarka {cnt['⚪']}" if cnt["⚪"] else ""
        L.append(f"**Siūlymas įrašams: ✅ priimti {cnt['✅']} · ⚠️ patikrinti {cnt['⚠️']} · ❌ atmesti {cnt['❌']}{tv}.** Botas tik siūlo; sprendžia žmogus.")
        if cnt["⚠️"]:
            n_ = cnt["⚠️"]
            L.append(f"Jūsų sprendimo reikia {n_} {'įrašui' if n_ % 10 == 1 and n_ % 100 != 11 else 'įrašams'} (⚠️).")
    elif ov:
        # Kai įrašų siūlymų nėra (pvz., pakeistas žodyno surinkimas ar .aff), sprendimą rodo bendras formų įvertinimas.
        why = "Įrašai nesikeitė" if not add and not rem else "Įrašų per daug, kad būtų vertinami po vieną"
        how = "todėl vertinamos visos pasikeitusios formos" if new or lost else "o priimamos formos nesikeitė"
        L.append(f"{why}, {how}. Botas tik siūlo; sprendžia žmogus.")
    if ex_line:
        L += ["", ex_line]
    sz = getattr(a, "size", None) or {}
    # Kai įrašai tie patys, o surinkto žodyno šaknys kitos, skaitytojui reikia žinoti, iš kur pokytis.
    rebuilt = " Surinktas žodynas vis tiek pasikeitė (žodyno surinkimo įrankiai ar .aff)." if not add and not rem and any(sz.get(k) and sz[k][0] != sz[k][1] for k in ("roots", "dic")) else ""
    # Tas pats įrašas gali būti dviejuose failuose, o porose jis vienas, todėl žymų pakeitimus skaičiuojame pagal pakeistas eilutes.
    ca, cr = collections.Counter(add), collections.Counter(rem)
    n_f = sum(min(ca[x], cr[r]) for r, x in flag_pairs)
    L += ["", f"Bazė `{a.base[:12]}`. Įrašų pridėta {spaced(len(add) - n_f)}, pašalinta {spaced(len(rem) - n_f)}{f', pakeistos žymos {spaced(n_f)} eilutėse' if flag_pairs else ''}; priimamų formų atsirado {spaced(len(new))}, dingo {spaced(len(lost))}.{rebuilt}", ""]
    if ov and (new or lost):
        # Artefakto adresas žinomas tik po įkėlimo, todėl workflow pakeičia šią žymę tikru adresu.
        L += overall_lines(ov, freq, getattr(a, "run_url", None), "SAKNYS_URL" if getattr(a, "sakniu_csv", None) else None)
    elif ov:
        # Be formų pokyčio formų lentelė tuščia, bet dydžio lentelė rodo pakeitimo poveikį.
        L += size_lines(ov.get("size"))
    cut = len(add) > MAX_ENTRIES or len(rem) > MAX_ENTRIES
    run_url = getattr(a, "run_url", None)
    full = f"[visa ataskaita ir CSV]({run_url})" if run_url else "visa ataskaita darbo santraukoje"
    if cut:
        L += [f"⚠️ Įrašų daugiau nei {MAX_ENTRIES}, todėl siūlymų kiekvienam įrašui nėra" + ("; žemiau tik formų pokyčiai" if new or lost else "") + ". Tokį PR verta skaidyti.", ""]
        if freq is not None and new:
            hm = getattr(a, "hmap", None) or hide_map(new, freq)
            hits = [(w, freq.get(w.lower(), 0)) + hm[w.lower()] for w in new if w.lower() in hm and wt(w, freq) < 50 and not is_real(w, *known_flags(a, w))]
            L += [f"Slepiamos klaidos: iš {len(new)} naujų formų {len(hits)} gali paslėpti dažno žodžio klaidą."
                  + (" Pvz.: " + ", ".join(f"*{w}* → *{nb}*" for w, _, nb, _ in sorted(hits, key=lambda x: -x[3])[:10]) if hits else ""), ""]
    if not new and not lost and not D:
        L.append("Priimamų formų aibė nepasikeitė.")
        a.full_md = "\n".join(L)
        return a.full_md
    frows = [r for r in rows if r[7][0] == "ž"]
    mrows = [r for r in rows if r[7][0] != "ž"]
    if frows:
        # Žymų keitimas ir prideda, ir atima formas, todėl jam atskira lentelė be šaltinių stulpelių, kurie čia nieko nesako.
        L += ["Žymų keitimas: šaknis ta pati, keičiasi tik žymos.", "",
              "| Įrašas | Sprendimas | Atsirado formų | Dingo formų | Klaidingi įspėjimai, ppm | Praleistos klaidos, ppm | Kodėl |", "|---|---|---|---|---|---|---|"]
        for (icon, word, label, _extra), what, d, _old, _hid, _sg, entry, rk in frows:
            fx = d["flags"]
            t = "~" if fx.get("est") else ""
            word = colored(icon.replace("\N{VARIATION SELECTOR-16}", "") + " " + word, icon)
            why = SHORT.get(label, label) + " " + ekalba(stem_of(entry))
            L.append(f"| {what} | {word} | {spaced(len(d['g']))} (savų {spaced(d['g_own'])}, tikrų {t}{spaced(fx['cnt']['g_real'])}) | {spaced(len(d['l']))} (savų {spaced(d['l_own'])}, tikrų {t}{spaced(fx['cnt']['l_real'])}) | "
                     f"{delta_cell(RM[rk]['fa'])} | {delta_cell(RM[rk]['kl'])} | {why} |")
        L += ["", ("Įrašui priskiriamos ir kitų įrašų formos, kurių galas yra jo forma (pvz., nebe|at|pažino → pažino); *savų*: paties įrašo formos. "
              "Tikra forma: ją priima DLKŽ6, ji yra ≥ 2 nepriklausomuose tekstynuose (BLKT be teisės ir kanceliarijos tekstų, knygos, KLASIUS, LKI ir DLKT, MATAS ir Semantika kartu kaip vienas) arba viename tekstyne nėra labai reta ir kartojasi (≥ 0,01 ppm ir ≥ 2 pavartojimai; BLKT ir knygose ≥ 2 tekstuose, DLKT ≥ 10 pavartojimų). "
              "Klaidingi įspėjimai ir praleistos klaidos: pokytis ppm kaip santraukoje (*geriau* – mažėja, *blogiau* – daugėja)."), ""]
    if mrows:
        hdr = "| Įrašas | Sprendimas | Kodėl | Klaidingi įspėjimai, ppm | Praleistos klaidos, ppm | Dokumentų dalis, bent % | Šaltiniai |" + (" DLKŽ6 turi, aff |" if dml is not None else "")
        L += [hdr, "|" + "---|" * (hdr.count("|") - 1)]
        head_len = len(L)
        changed_all = set(new) | set(lost)
        more = []
        for (icon, word, label, extra), what, d, old, hid, sg, entry, rk in mrows:
            sg = shown_signals(sg, (icon, word, label, extra))
            n = d["n"]
            formu = spaced(n)
            # Taisymui rodoma ir sena reikšmė, kad matytųsi, kuri rašyba vartojama.
            def pp(k, d=d, old=old):
                v = fppm(d[k]) if d.get(k) is not None else ""
                if old is not None and old.get(k) is not None:
                    v += f" ({fppm(old[k])})"
                return v
            # Kodėl langelyje tik trumpa priežastis; dublio priežastis veda į kitą įrašą su ta pačia šaknimi.
            why = dup_link(a, SHORT.get(label, label), label, entry, what)
            # Siūlomą žymą rodome langelyje, nes be jos žmogus nežino, ką tikrinti.
            if label == "siūloma kita žyma" and extra:
                why += f": {extra}"
            v = d.get("vlkk")
            if v:
                # Teiktina forma rodoma atskirai nuo priežasties, kad neatrodytų kaip atmetimo priežastis.
                vl = f"[VLKK]({vlkk_url(stem_of(entry), v)})"
                why += f"; {vl} teiktina: {v[1]}" if v[1] else f"; {vl} neteiktinas"
            why += " " + ekalba(stem_of(entry))
            # GitHub emoji žymę ⚠️ įterpia ir į matematiką, todėl naudojame paprastą simbolį be emoji varianto.
            word = colored(icon.replace("\N{VARIATION SELECTOR-16}", "") + " " + word, icon)
            # Skaičius yra nepriklausomų tekstynų skaičius, kaip ir priežastyje „šaltinių N“; susiję tekstynai rodomi kartu.
            corp = d.get("source_names") or []
            m = f"{len(corp)}: {', '.join(corp)}" if corp else "0"
            if len(d.get("form_src") or []) >= 2 and set(d["form_src"]) - set(corp):
                m += f" (formų: {', '.join(d['form_src'])})"
            fm = getattr(a, "fmap", None) or {}
            # Kai įrašas nekeičia formų, skaičius 0/0 nieko nesako, todėl langelis tuščias.
            chg = [w for w in d["forms"] if w in changed_all]
            sug_s = suggest(fm.get('sem'), stem_of(entry))
            if not sug_s and d["sem"] and sem is not None:
                sug_s = other_roots(a, "sem", [w for w in chg if w in sem], stem_of(entry))
            z = (getattr(a, "zymos", None) or {}).get(entry)
            # Kai statistinis vertimas žymės nežino, rodome analogų siūlymą, kad langelyje būtų įrašas, ne /?.
            if z:
                sug_s = sug_s.replace("`/?`", "`" + " ".join(z[0][4]) + "`")
            s = f"{d['sem']}/{n}{sug_s}" if d["sem"] is not None and n else ""
            dm = ""
            if dml is not None:
                sug_d = suggest(fm.get('dml'), stem_of(entry))
                if z:
                    sug_d = sug_d.replace("`/?`", "`" + " ".join(z[0][4]) + "`")
                if not sug_d and d["dml6"]:
                    sug_d = other_roots(a, "dml", [w for w in chg if w in dml["forms"]], stem_of(entry))
                dm = f" {marked(sg['dml6'], str(d['dml6']) + '/' + str(n) + sug_d) if n else ''} |"
            # Laiko langelis sujungia kategoriją, pirmuosius metus ir dabartinį dažnį, kad lentelė būtų siauresnė.
            laikas = ", ".join(x for x in (d.get("trend", ""), str(d["first"]) if d.get("first") else "",
                                           pp('ppm_2016') if d.get("ppm_2016") is not None else "") if x)
            # Kodėl langelyje paliekame tik priežastį ir nuorodas: skaičiai yra kituose stulpeliuose.
            why_short = re.sub(r"\s+", " ", why).strip()
            rm = RM[rk]
            # Dokumentų dalis rodo, kiek tekstų paliečia įrašo klaidingų įspėjimų pokytis, todėl ją spalviname to pokyčio kryptimi.
            fa_dir = 0 if abs(rm["fa"]) < 1e-12 or not rm["dok"] else (1 if rm["fa"] < 0 else -1)
            # BLKT ir tekstynų balsai yra apie tą patį vartojimą, todėl langelyje rodome vieną ženklą, o prieštaravimas svarbesnis.
            src_sig = min(sg["blkt"], sg["matas"]) if min(sg["blkt"], sg["matas"]) < 0 else max(sg["blkt"], sg["matas"])
            L.append(f"| {what} | {word} | {why_short} | {delta_cell(rm['fa'])} | {delta_cell(rm['kl'])} | {valued(fa_dir, share_cell(rm['dok'], ''))} | "
                     f"{marked(src_sig, m)} |{dm}")
            more.append(f"| {what} | {hid} | {formu} | {marked(sg['sem'], s)} | {pp('ppm_groz')} | {pp('ppm_kita')} | {laikas} |")
        table = L[head_len:]
        # Darbo santrauka talpina iki 1 MiB, todėl visa lentelė eina ten, o komentarui lentelei paliekame 40 000 baitų.
        size, shown = len("\n".join(L[:head_len]).encode("utf-8")), 0
        math = math_count("\n".join(L[:head_len]))
        for line in table:
            # GitHub komentare atvaizduoja ne daugiau kaip 500 formulių, o legendai ir kitoms skiltims paliekame atsargą.
            if size > 40000 or math + math_count(line) > MAX_MATH:
                break
            size += len(line.encode("utf-8")) + 1
            math += math_count(line)
            shown += 1
        del L[head_len + shown:]
        note_at = len(L)
        if shown < len(mrows):
            rest = collections.Counter(r[0][0] for r in mrows[shown:])
            L += ["", (f"⚠️ Lentelė netilpo į komentarą: parodyta {shown} iš {len(mrows)} įrašų, pirmiausia ❌ ir ⚠️. "
                       f"Nerodyta: ✅ {rest['✅']}, ⚠️ {rest['⚠️']}, ❌ {rest['❌']}, ⚪ {rest['⚪']}; {full}.")]
        if budget["cut"]:
            L += ["", f"⚠️ Slepiamų klaidų paieška sustojo po {getattr(a, 'risk_limit', RISK_LIMIT)} formų, todėl dalies įrašų stulpelis *Slepia* neišsamus."]
        # Reikšmių žodžiai ir šaltinių ženklai reiškia skirtingus dalykus, todėl juos paaiškiname atskirai.
        L += ["", f"Įrašų lentelėje *geriau* ir *blogiau* rodo žodyno pokytį (dokumentų dalis – pagal klaidingų įspėjimų kryptį); {YES} – šaltinis palaiko pakeitimą, {NO} – jo kriterijus lėmė ❌ ar ⚠️."]
        # Antrinė lentelė įterpiama pabaigoje, kai žinomas viso komentaro dydis, kad ji neišstumtų kriterijų.
        more_at, more_rows = len(L), more[:min(shown, a.rows)]
    own_new = {w for k, ws in ef.items() if k[0] == "+" for w in ws} | {w for d in flag_rows for w in d["g"]}
    own_lost = {w for k, ws in ef.items() if k[0] == "-" for w in ws} | {w for d in flag_rows for w in d["l"]}
    other_new = [w for w in new if w not in own_new]
    other_lost = [w for w in lost if w not in own_lost]
    if cut:
        # Kai dalis įrašų neišskleista, negalime atskirti jų formų, todėl rodome visus pokyčius.
        other_new, other_lost = new, lost
    if ov and not D:
        # Be įrašų visi pokyčiai jau parodyti bendro pokyčio lentelėje.
        other_new, other_lost = [], []
    if other_new or other_lost:
        # Tokie pokyčiai kyla iš kitų įrašų, nes žodyno surinkimas sujungia įrašus su priešdėliais.
        note = ("Įrašų per daug, todėl čia visos pasikeitusios formos, taip pat ir lentelėje nerodytų įrašų." if cut
                else "Šios formos priklauso kitiems įrašams: žodyno surinkimas (sutrauka.py) juos sujungė kitaip. Patikrinkite, ar tai norima.")
        L += ["", "### ⚠️ Kiti pokyčiai", ""] + ([note, ""] if cut else [])
        for title, ws in (("Atsirado", other_new), ("Dingo", other_lost)):
            if ws:
                ents = [] if cut else other_entries(a, "+" if title == "Atsirado" else "-", ws)
                f = (lambda w: freq.get(w.lower(), 0)) if freq is not None else (lambda w: 0)
                blkt = sum(f(w) for w in ws) if freq is not None else None
                ex = ", ".join(sorted(ws, key=lambda w: (-f(w), w))[:8])
                money = ""
                if ov and freq is not None:
                    # Nauda ir kaina skaičiuojamos kaip bendrame pokytyje, kad įrašų ir šių formų sumos sutaptų su bendra.

                    def real(w):
                        return ov["src"].get(w, {}).get("real", False)

                    if title == "Atsirado":
                        wsset = set(ws)
                        money = f"; nauda {rel(round(sum(wt(w, freq) for w in ws if real(w))))} ppm, kaina {rel(round(sum(max(wt(w, freq), 1) for w, _, _, _ in ov['hits'] if w in wsset)))} ppm"
                    else:
                        uw = {w for w, _, _, _ in ov.get("uncov", [])}
                        money = f"; nauda {rel(round(sum(max(wt(w, freq), 1) if w in uw else wt(w, freq) for w in ws if not real(w))))} ppm, kaina {rel(round(sum(max(wt(w, freq), 1) for w in ws if real(w))))} ppm"
                usage = f"{rel(blkt)} ppm{money}" if blkt else "0 ppm"
                if ents:
                    shown_e = ", ".join(ents[:8]) + (f" ir dar {len(ents) - 8}" if len(ents) > 8 else "")
                    L.append(f"- {title} {spaced(len(ws))} {kiek(len(ws), 'forma', 'formos', 'formų')} iš {spaced(len(ents))} {kiek(len(ents), 'įrašo, kurio', 'įrašų, kurių', 'įrašų, kurių')} PR nekeitė: {shown_e}. "
                             f"PR pakeitė kitus tos šaknies įrašus, todėl sutrauka.py šiuos įrašus sujungia kitaip. "
                             + (f"Formų dažnis {usage}. Pvz.: {ex}" if blkt else f"Tekstynuose šių formų nėra. Pvz.: {ex}"))
                else:
                    L.append(f"- {title} formų: {spaced(len(ws))} ({usage}), pvz.: {ex}")
    risky = [(k[1], r) for k, d in D.items() if k[0] == "+" for r in d["risky"]]
    if risky:
        rshow = sorted(risky, key=lambda x: -x[1][3])[:a.rows]
        extend_weight(a, {r[2] for _, r in rshow}, totals)
        L += ["", "<details><summary>Formos, kurios gali paslėpti dažno žodžio klaidą</summary>", "",
              "| Įrašas | Nauja forma | Dažnis, ppm | Dažnesnis žodis | Dažnis, ppm |", "|---|---|---|---|---|"]
        for e, (w, _, nb, *_) in rshow:
            L.append(f"| `{e}` | {w} | {rel(round(wt(w, freq)))} | {nb} | {rel(round(wt(nb, freq)))} |")
        if len(risky) > a.rows:
            L += ["", f"Rodoma {a.rows} iš {len(risky)}; visos yra CSV faile."]
        L += ["", "</details>"]
    if D and types is not None:
        L += ["", "<details><summary>Kur vartojama ir dažniausios formos</summary>", "",
              "| Įrašas | Daugiausia | Būdingiausia | Dažniausios formos |", "|---|---|---|---|"]
        # ❌ ir ⚠️ įrašai eina pirmi, nes juos žmogus tikrina.
        vk = {r[7]: order[r[0][0]] for r in rows if r[7][0] in "+-"}
        for k, d in sorted(D.items(), key=lambda kv: (vk.get(kv[0], 2), kv[0][0], -(kv[1]["blkt"] or 0)))[:a.rows]:
            w1, w2 = d["where"] or ("", "")
            L.append(f"| {'+' if k[0] == '+' else '−'} `{k[1]}` | {w1} | {w2} | {', '.join(d['top'])} |")
        if len(D) > a.rows:
            L += ["", f"Rodoma {a.rows} iš {len(D)}."]
        L += ["", "</details>"]
    krit_at = len(L)
    L += ["", "<details><summary>Kriterijai</summary>", "",
          ("**Tikra forma**: ją priima DLKŽ6; arba ji yra ≥ 2 nepriklausomuose tekstynuose; arba viename tekstyne ji ≥ 0,01 ppm, ≥ 2 kartus ir ≥ 2 tekstuose (DLKT ≥ 10 kartų). "
          "Nepriklausomi tekstynai: BLKT be teisės ir kanceliarijos tekstų, knygos, KLASIUS, LKI; DLKT, MATAS ir Semantika kartu yra vienas (*DLKT*)."),
          "",
          (f"**Dažnis**: bendrinės kalbos ppm (BLKT be teisės ir kanceliarijos tekstų ir knygos). Dažnas ≥ {fppm(PPM_FREQUENT)}, vartojamas ≥ {fppm(PPM_USED)}, labai retas < {fppm(PPM_RARE)}. "
          f"**Keli šaltiniai**: ≥ 2 nepriklausomi tekstynai (dideliuose ≥ {SOURCE_MIN} kartų, mažuose ≥ {SMALL_MIN}, Semantika ≥ ¼ formų)."),
          "",
          "**Pridėti**",
          "",
          "1. ❌ nieko nekeičia (formas jau priima kiti įrašai); ❌ dingsta kitų įrašų tikros formos, kai jų kaina × 3 ≥ naudai.",
          "2. ✅ DLKŽ žodis, kai ≥ ¾ jo formų tikros; ⚠️, kai jo netikros formos slepia klaidas.",
          "3. ❌ slepia klaidą: slepiamų formų kaina × 3 ≥ naudai (⚠️, kai žodis žinomas).",
          "4. ⚠️ trumpalaikis: žodis yra ≥ 20 BLKT tekstų, o daugiau nei pusė metinių dažnių (tekstų su žodžiu ppm pagal metus) sumos tenka vieniems iš paskutinių dvejų metų.",
          f"5. ✅ dažnas; ⚠️ srities žodis, kai daugiau pavartojimų teisės ir kanceliarijos tekstuose nei kitur; ✅ vartojamas ≥ 2 šaltiniuose; ✅ dažnėja, kai naujausių {RECENT} metų dažnis atitinka tas ribas.",
          "6. ❌ labai retas arba retas viename šaltinyje; kitaip ⚠️.",
          "",
          "**Pašalinti**",
          "",
          "1. ❌ DLKŽ6 turi šaknį arba ≥ ¼ dingstančių formų (mažiau ⚠️).",
          "2. ❌ vartojamas: formos ≥ 2 nepriklausomuose tekstynuose.",
          "3. ⚠️ tikros formos, bet vienas šaltinis.",
          "4. ✅ netikras ir slepia dažnų žodžių klaidas, net jei jį priima Semantika.",
          "5. ⚠️ kitaip (taip pat, kai jį priima tik Semantika).",
          "",
          "**Taisyti** (šaknys skiriasi ≤ 2 raidėmis): ✅, kai naujos formos dažnesnės už senas; kitaip ❌. Sugadinta eilutė (be /): ✅, jei naujas įrašas neslepia klaidų.",
          "",
          ("**Bendras pokytis** (ir žymų keitimas) matuoja tik du dalykus. *Klaidingi įspėjimai*: tikrų žodžių formos, kurių žodynas nepriima. "
           "*Praleistos klaidos*: priimamos formos, kurios gali būti dažno žodžio klaida (artimas dažnesnis kaimynas, bet ne kita tos pačios lemos forma, kuri skiriasi tik galūne) arba yra sąraše tools/ci/klaidingi.txt. "
           "*Prieš* ir *Po* yra pasikeitusių formų dažnis bazėje ir PR šakoje. "
           "Bendrinė kalba: trijų šaltinių ppm vidurkis (BLKT be teisės ir kanceliarijos tekstų; knygos; DLKT, KLASIUS, MATAS ir LKI be dokumentų). "
           "Kanceliarinė kalba: BLKT teisės ir kanceliarijos tekstų ir kitų tekstynų dokumentų ppm vidurkis. Formos, kurių nėra nė viename tekstyne, yra 0 ppm."),
          "",
          (f"Nauda – sumažėję klaidingi įspėjimai ir praleistos klaidos, kaina – padidėję. ❌, kai kaina × 3 ≥ naudai ir kaina ≥ {fppm(NEZYMU_PPM)} ppm; "
           f"⚠️ pripūtimas, kai pakeistų įrašų nevartojamų formų dalis išauga daugiau nei {BLOAT_PP} procentinių punktų arba atsiranda daugiau nei {spaced(BLOAT_FORMS)} naujų nevartojamų formų; "
           f"⚠️, kai žodynas auga > {SIZE_LIMIT_PCT} %; ✅, kai nauda > 0; ⚪, kai vartojamų formų pokyčio nėra. "
           f"Kai nauda ir kaina abi < {fppm(NEZYMU_PPM)} ppm, kalbos pokytis nežymus: ✅ švaresnis žodynas, kai nevartojamų formų dalis sumažėja daugiau nei {BLOAT_PP} p. p.; ⚠️ pripūtimas pagal tą pačią taisyklę; kitaip ⚪. "
           "Sprendimą lemia bendrinė kalba; kai visi pakeisti įrašai yra lietuviu.teise, – kanceliarinė. "
           "Įrašų lentelėje lietuviu.teise įrašų ppm stulpeliai rodo kanceliarinę kalbą; įrašų taisyklių (pridėti, pašalinti, taisyti) kriterijai nesikeičia."),
          "",
          ("*Dokumentų dalis*: BLKT ir knygų tekstų su dažniausia forma dalis, tai apatinė riba. *Švarumas*: kokia įrašų su pasikeitusiomis formomis formų dalis nevartojama. "
           "*Rizika*: naujos nevartojamos formos, kurios gali būti dažno žodžio klaida. "
           "⚪ *tvarka*: visos pasikeitusios įrašo formos nevartojamos ir nė viena nėra galima klaida; tokie įrašai bendro sprendimo nekeičia, o ❌ lieka."),
          "",
          "VLKK neteiktinumas nėra atmetimo priežastis. Sprendžia žmogus.",
          "",
          f"Šaltiniai: {', '.join(src)}.",
          "", "</details>"]
    if more_at is not None and more_rows:
        h2 = f"| Įrašas | Slepia, ppm (formas) | Formų | Sem2 turi, aff | Grožinė, ppm (buvo) | Kita, ppm (buvo) | Laikas (nuo metų, dažnis nuo {NAUJI_METAI} m.), ppm (buvo) |"
        frame = ["", "<details><summary>Kiti įrašų duomenys</summary>", "", h2, "|" + "---|" * (h2.count("|") - 1), "", f"Rodoma {len(more_rows)} iš {len(mrows)}; visi yra CSV faile.", "", "</details>"]
        # Antrinei lentelei lieka tik tai, kas netelpa į komentaro ribą po visų kitų skilčių, todėl kriterijai visada telpa.
        used_m = math_count("\n".join(L))
        size_ = len("\n".join(L + frame).encode("utf-8"))
        extra_rows = []
        for line in more_rows:
            if used_m + math_count(line) > MAX_MATH or size_ + len(line.encode("utf-8")) + 1 > 57000:
                break
            used_m += math_count(line)
            size_ += len(line.encode("utf-8")) + 1
            extra_rows.append(line)
        if extra_rows:
            block = frame[:5] + extra_rows + ([] if len(extra_rows) == len(mrows) else ["", f"Rodoma {len(extra_rows)} iš {len(mrows)}; visi yra CSV faile."]) + ["", "</details>"]
            L[more_at:more_at] = block
            krit_at += len(block)
    if table and shown < len(table):
        Lf = L[:head_len] + table + L[head_len + shown:note_at] + L[note_at + 2:]
        a.full_md = "\n".join(Lf)
        if math_count(a.full_md) > 500:
            a.full_md = plain(a.full_md)
        # Santraukos riba yra 1 MiB baitų, o lietuviškos raidės ir emoji užima kelis baitus, todėl kerpame baitais ties eilute.
        b = a.full_md.encode("utf-8")
        if len(b) > 1000000:
            a.full_md = b[:990000].decode("utf-8", "ignore").rsplit("\n", 1)[0] + "\n\n⚠️ Ataskaita sutrumpinta; visi įrašai yra CSV faile."
    out = "\n".join(L)
    if a.full_md is None:
        a.full_md = out
    # Paskutinė apsauga: komentarų workflow priima iki 60 000 baitų, todėl kerpame baitais ties eilute ir uždarome skiltis.
    b = out.encode("utf-8")
    if len(b) > 58000:
        # Kriterijai paaiškina sprendimą, todėl kerpame tik jų priekį, o kriterijus pridedame visus.
        krit = "\n".join(L[krit_at:])
        body = "\n".join(L[:krit_at]).encode("utf-8")
        out = body[:57000 - len(krit.encode("utf-8")) - 300].decode("utf-8", "ignore").rsplit("\n", 1)[0]
        out += "\n\n</details>" * max(0, out.count("<details>") - out.count("</details>"))
        out += "\n\n⚠️ Ataskaita sutrumpinta, nes netilpo į GitHub komentarą; visa ataskaita yra CI darbo santraukoje.\n" + krit
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    f = s.add_parser("failai", help="patikrina žodyno failus ir kontrolinius žodžius")
    f.add_argument("--baze", dest="base", default="", help="bazinė versija; klaida tik dėl naujų problemų")
    c = s.add_parser("pakeitimai", help="parašo pakeistų įrašų ataskaitą PR komentarui")
    c.add_argument("--baze", dest="base", required=True)
    c.add_argument("--blkt", help="BLKT dažnių failas (žodis TAB skaičius, gali būti .gz) arba ci-formos.parquet")
    c.add_argument("--matas", help="MATAS CoNLL-U .zip arba formų sąrašas (forma TAB dažnis, gali būti .gz)")
    c.add_argument("--semantika", help="Hunspell žodyno kelias be plėtinio, pvz. .../lt_LT")
    c.add_argument("--dml6", help="DLKŽ6 Hunspell žodyno kelias be plėtinio, pvz. .../lt_LT_DML6")
    c.add_argument("--knygos", help="knygų formų lentelė ci-knygos.parquet su ci-knygos.meta.json (rinkinys andriusval/lithuanian-corpora-ci-forms)")
    c.add_argument("--kiti", dest="kiti_path", help="kitų tekstynų formų lentelė ci-kiti.parquet (rinkinys andriusval/lithuanian-corpora-ci-forms)")
    c.add_argument("--dlkz", help="DLKŽ6 ir Jungtinio tekstyno formų lentelė dlkz-formos.parquet (rinkinys andriusval/dml6-hunspell)")
    c.add_argument("--lemos-saltinis", dest="lemos_saltinis", action="append", default=[], help="lemų sąrašas žymių siūlymui (DLKŽ6 dlkz-lemos.parquet, MATAS ar SIMAS anotacija.parquet); galima kartoti")
    c.add_argument("--vlkk", help="VLKK neteiktinų žodžių lentelė neteiktini.parquet (rinkinys andriusval/vlkk-language-errors)")
    c.add_argument("--pr-url", dest="pr_url", help="PR adresas, kad įrašai būtų nuorodos į jų eilutes")
    c.add_argument("--head", help="PR šakos versija, kad nuorodų eilutės sutaptų su „Files changed“")
    c.add_argument("--run-url", dest="run_url", help="CI darbo adresas, kur yra visa ataskaita ir CSV")
    c.add_argument("--pilna", help="kur įrašyti visą ataskaitą (darbo santraukai)")
    c.add_argument("--csv", help="kur įrašyti visų įrašų CSV")
    c.add_argument("--santrauka", help="kur įrašyti trumpą santrauką PR aprašymui (sprendimas, matai, pavyzdžiai)")
    c.add_argument("--patikros-podelis", dest="patikros_podelis", help="katalogas Semantikos ir DLKŽ6 atsakymams formoms (CI laiko jį actions/cache)")
    c.add_argument("--podelis", help="katalogas, kuriame vietiniai paleidimai laiko žodynų formas (CI jo nenaudoja)")
    c.add_argument("--sakniu-csv", dest="sakniu_csv", help="kur įrašyti pasikeitusias formas, sugrupuotas pagal šaknį su žymomis")
    c.add_argument("--risk-seconds", dest="risk_seconds", type=int, default=RISK_SECONDS)
    c.add_argument("--rows", type=int, default=40)
    c.add_argument("--risk-limit", type=int, default=RISK_LIMIT)
    a = p.parse_args()
    sys.exit(cmd_files(a) if a.cmd == "failai" else cmd_changes(a))


if __name__ == "__main__":
    main()
