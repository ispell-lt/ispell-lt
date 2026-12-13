#!/usr/bin/env python3
"""Žodyno patikros CI darbui: failai (šaltinių patikra) ir pakeitimai (formų ataskaita)."""

import argparse, collections, csv, gzip, hashlib, io, os, random, re, shutil, subprocess, sys, tempfile, time, urllib.parse, zipfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


DICTS = ["lietuviu." + x for x in "zodziai jargon vardai veiksmazodziai ivpk ivairus".split()]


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
    try:
        return int(run([sys.executable, "-c", code, "hunspell", "-i", "UTF-8", "-d", dic, "-l"]).split()[0]) * 1024
    except (subprocess.CalledProcessError, ValueError, IndexError):
        return None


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


def aff_rules(aff, conf):
    # Sąlygas imame iš myspell formos, nes ją sukuria tas pats konverteris, kurį naudoja make myspell.
    with tempfile.TemporaryDirectory() as d:
        pa, pc = os.path.join(d, "a.aff"), os.path.join(d, "c.aff")
        open(pa, "w", encoding="utf-8").write(aff)
        open(pc, "w", encoding="utf-8").write(conf)
        # Laikiną failą rašome UTF-8, todėl -d nurodo tai net tada, kai senos bazės antraštėje parašyta ISO-8859-13.
        p = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "ispell2myspell.py"), "-c", pc, "-d", "UTF-8", "-e", "UTF-8", "-s", pa],
                           capture_output=True, cwd=ROOT)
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
        bad = sorted(set(c for c in fl if c not in flags))
        if bad:
            out.append(((name, "žymė", e), f"{where}: nežinoma žymė {''.join(bad)}: {e}"))
        unfit = sorted(set(c for c in fl if rules and c in rules and not fits(w, rules[c])))
        if unfit:
            out.append(((name, "netinka", e), f"{where}: žymė {''.join(unfit)} netinka žodžiui (nesukuria formų): {e}"))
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
    conf = open(os.path.join(ROOT, "etc", "myspell", "myspell.aff"), encoding="utf-8").read()
    flags = aff_flags(aff)
    rules = aff_rules(aff, conf)
    now = []
    for d in DICTS:
        now += problems(d, open(os.path.join(ROOT, d), "rb").read(), flags, rules)
    old, brules = set(), None
    base = resolve_base(a.base)
    if base:
        baff = git_show(base, "lietuviu.aff") or ""
        bflags = aff_flags(baff)
        brules = aff_rules(baff, git_show(base, "etc/myspell/myspell.aff") or conf) if baff else None
        for d in DICTS:
            # Bazės failą duodame baitais, kad ir ten būtų užfiksuota koduotės problema, jei ji jau buvo.
            p = subprocess.run(["git", "show", f"{base}:{d}"], capture_output=True, cwd=ROOT)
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
        good = [w for w in open(os.path.join(HERE, "teisingi.txt"), encoding="utf-8").read().split() if w]
        bad = [w for w in open(os.path.join(HERE, "klaidingi.txt"), encoding="utf-8").read().split() if w]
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
    aff = open(prefix + ".aff", "rb").read()
    if re.search(rb"^SET\s+UTF-8", aff, re.M):
        return
    text = re.sub(r"^SET\s+\S+\n", "", decode(aff), flags=re.M)
    open(prefix + ".aff", "w", encoding="utf-8").write("SET UTF-8\n" + text)
    open(prefix + ".dic", "w", encoding="utf-8").write(decode(open(prefix + ".dic", "rb").read()))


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


def comm(flag, a, b):
    # Eilutės su tarpais nėra viena forma, o hunspell -l jas skaidytų į dalis.
    out = run(["comm", flag, a, b], env=dict(os.environ, LC_ALL="C")).split("\n")
    return [w for w in out if w and not any(c.isspace() for c in w)]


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
# Dažnumo ribos pavartojimais milijonui bendrinės kalbos žodžių, kaip kriterijuose.
PPM_FREQUENT, PPM_USED, PPM_RARE = 1.0, 0.1, 0.01
# Tekstų rūšis laikoma šaltiniu, kai įrašo formos joje pasitaiko bent tiek kartų.
SOURCE_MIN = 10
STRIP = str.maketrans("ąčęėįšųūž", "aceeisuuz")


def load_blkt(path, wanted=()):
    # Tipų dažnius laikome tik reikalingoms formoms, nes visas sąrašas turi 7 mln. eilučių.
    if not path or not os.path.exists(path):
        return None, None, None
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
                totals = [x + y for x, y in zip(totals, v)]
                if w in wanted:
                    old = types.get(w)
                    types[w] = v if old is None else [x + y for x, y in zip(old, v)]
    return freq, (types if idx else None), (totals if idx else None)


def where(ws, types, totals):
    # Daugiausia: tipas su didžiausia dalimi; būdingiausia: tipas, kuriame santykinis dažnis didžiausias.
    if types is None:
        return None
    v = [0] * len(TYPES)
    for w in {x.lower() for x in ws}:
        for i, n in enumerate(types.get(w, ())):
            v[i] += n
    s = sum(v)
    if s < 3:
        return "", ""
    top = max(range(len(TYPES)), key=lambda i: v[i])
    all_ = sum(totals)
    ratio = [(v[i] / s) / (totals[i] / all_) if totals[i] else 0 for i in range(len(TYPES))]
    rel = max(range(len(TYPES)), key=lambda i: ratio[i])
    return f"{TYPE_NAMES[TYPES[top]]} {round(100 * v[top] / s)} %", f"{TYPE_NAMES[TYPES[rel]]} ×{ratio[rel]:.1f}"


def load_matas(path):
    if not path or not os.path.exists(path):
        return None
    words = set()
    if path.endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.endswith(".conllu"):
                    # MATAS v3 yra 196 MB, todėl skaitome eilutėmis, o ne visą failą į atmintį.
                    for line in io.TextIOWrapper(z.open(n), encoding="utf-8", errors="replace"):
                        p = line.split("\t")
                        if len(p) >= 3 and p[0].isdigit():
                            words.add(p[1].lower())
        return words
    # Formų sąrašas: forma TAB dažnis, eilutės su # yra komentarai.
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8") as f:
        for line in f:
            if line.strip() and not line.startswith("#"):
                words.add(line.split("\t", 1)[0].lower())
    return words


_STRIP_IDX = {}


def strip_index(freq):
    # Žodis be diakritikų yra dažna klaida, todėl dažnus žodžius indeksuojame ir pagal raides be diakritikų.
    if id(freq) not in _STRIP_IDX:
        idx = collections.defaultdict(list)
        for c, n in freq.items():
            if n >= 1000 and c.translate(STRIP) != c:
                idx[c.translate(STRIP)].append(c)
        _STRIP_IDX.clear()
        _STRIP_IDX[id(freq)] = idx
    return _STRIP_IDX[id(freq)]


def load_vlkk(path):
    # VLKK neteiktinas žodis nėra atmetimo priežastis, todėl sąrašas naudojamas tik žymai ir REP pasiūlymui.
    if not path or not os.path.exists(path):
        return None
    out = {}
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8") as f:
        rd = csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
        for r in rd:
            if r.get("zodziu") == "1" and r.get("forma_maz"):
                out.setdefault(r["forma_maz"], (r.get("statusas", ""), r.get("teiktina", "")))
    return out


def neighbour(w, freq):
    # Ieškome dažno žodžio per vieną redagavimą: nauja forma gali paslėpti jo rašybos klaidą.
    w = w.lower()
    own = freq.get(w, 0)
    best = None
    cands = set(strip_index(freq).get(w.translate(STRIP), ()))
    for i in range(len(w) + 1):
        for c in ALPHABET:
            cands.add(w[:i] + c + w[i:])
            if i < len(w):
                cands.add(w[:i] + c + w[i + 1:])
        if i < len(w):
            cands.add(w[:i] + w[i + 1:])
        if i < len(w) - 1:
            cands.add(w[:i] + w[i + 1] + w[i] + w[i + 2:])
    cands.discard(w)
    for c in cands:
        n = freq.get(c, 0)
        if n >= 1000 and n >= 100 * max(own, 1) and (best is None or n > best[1]):
            best = (c, n)
    return best


def hide_map(words, freq):
    # Kaimynus ieškome per dažnų žodžių raktų rodyklę, nes visų naujų formų redagavimų perrinkimas milijonams formų per lėtas.
    top = {w: n for w, n in freq.items() if n >= 1000}
    full, dels, pos, trans = top, collections.defaultdict(list), collections.defaultdict(list), collections.defaultdict(list)
    sidx = strip_index(freq)
    for c in top:
        for i in range(len(c)):
            k = c[:i] + c[i + 1:]
            dels[k].append(c)
            pos[(k, i)].append(c)
            if i < len(c) - 1 and c[i] != c[i + 1]:
                trans[c[:i] + c[i + 1] + c[i] + c[i + 2:]].append(c)
    out = {}
    for w in words:
        w = w.lower()
        own = freq.get(w, 0)
        if own >= 50:
            continue
        cands = set(dels.get(w, ())) | set(trans.get(w, ())) | set(sidx.get(w.translate(STRIP), ()))
        for i in range(len(w)):
            k = w[:i] + w[i + 1:]
            if k in full:
                cands.add(k)
            cands.update(pos.get((k, i), ()))
        cands.discard(w)
        best = max(((c, top[c]) for c in cands if top[c] >= 100 * max(own, 1)), key=lambda x: (x[1], x[0]), default=None)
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
    out = subprocess.run(["unmunch", p, dic + ".aff"], capture_output=True, cwd=ROOT).stdout.decode("utf-8", "replace")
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
        mb = subprocess.run(["git", "merge-base", base, head], capture_output=True, text=True, cwd=ROOT).stdout.strip()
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
            open(a.pilna, "w", encoding="utf-8").write(msg + "\n")
        if a.csv:
            open(a.csv, "w", encoding="utf-8").write("")
        return 0
    matas = load_matas(a.matas)
    head = build_head()
    tmp = tempfile.mkdtemp(prefix="ispell-lt-")
    try:
        wt = build_base(a.base, tmp)
        base = os.path.join(wt, "build", "myspell", "lt_LT")
        bf = forms(base, os.path.join(tmp, "b.txt"), getattr(a, "podelis", None))
        # Variantų formos kaskart kitos, todėl podėlyje laikome tik bazės formas, su kuriomis lyginami visi variantai.
        hf = forms(head, os.path.join(tmp, "h.txt"))
        new = comm("-13", bf, hf)
        lost = comm("-23", bf, hf)
        # Žodyno dydis rodo pakeitimo kainą programoms, todėl jį rodome šalia formų pokyčio.
        a.size = {"forms": (int(run(["wc", "-l", bf]).split()[0]), int(run(["wc", "-l", hf]).split()[0])),
                  "roots": (dic_roots(base + ".dic"), dic_roots(head + ".dic")),
                  "dic": (os.path.getsize(base + ".dic"), os.path.getsize(head + ".dic")),
                  "mem": (hunspell_mem(base), hunspell_mem(head))}
        # unmunch nežino didžiųjų raidžių taisyklių, todėl patikriname tikru Hunspell.
        new = sorted((hunspell_list(base, new) & set(new)) - hunspell_list(head, new)) if new else []
        lost = sorted((hunspell_list(head, lost) & set(lost)) - hunspell_list(base, lost)) if lost else []
        add, rem = changed_entries(a.base)
        ef = {}
        # Labai didelio PR įrašų po vieną nevertiname: ataskaita lieka formų lygio.
        if len(add) <= MAX_ENTRIES and len(rem) <= MAX_ENTRIES:
            ef = accepted({("+", e): entry_forms(e, head, tmp) for e in add}, head)
            ef.update(accepted({("-", e): entry_forms(e, base, tmp) for e in rem}, base))
        allf = {w for ws in ef.values() for w in ws}
        freq, types, totals = load_blkt(a.blkt, {w.lower() for w in allf | set(new) | set(lost)})
        sem = None
        if has_dic(a.semantika):
            sem = allf - hunspell_list(a.semantika, sorted(allf)) if allf else set()
        dml = None
        if has_dic(a.dml6):
            st = sorted({stem_of(e) for _, e in ef})
            dml = {"stems": set(st) - hunspell_list(a.dml6, st) if st else set(),
                   "forms": allf - hunspell_list(a.dml6, sorted(allf)) if allf else set()}
        a.lines = entry_lines(a.base, a.head)
        chk = set(new) | set(lost)
        a.hmap = hide_map(new, freq) if freq is not None else None
        if len(chk) > BIG_CHANGE and freq is not None:
            # Milijonų formų Hunspell patikra trunka valandą, todėl tikriname BLKT formas, galimai slepiančias klaidas ir kitų formų imtį.
            rest = sorted(w for w in chk if not freq.get(w.lower(), 0) and w.lower() not in a.hmap)
            chk = (chk - set(rest)) | set(random.Random(0).sample(rest, min(CHECK_SAMPLE, len(rest))))
            a.checked = chk
        # Bendram įvertinimui reikia žinoti, kurias pasikeitusias formas priima Semantika.
        if has_dic(a.semantika) and chk:
            a.sem_rej = hunspell_list(a.semantika, sorted(chk))
        if has_dic(a.dml6) and chk:
            a.dml_rej = hunspell_list(a.dml6, sorted(chk))
        if new or lost:
            a.roots = {"+": stems(head, [w for w in new if w in chk]), "-": stems(base, [w for w in lost if w in chk])}
            a.dicfl = {"+": dic_flags(head), "-": dic_flags(base)}
            # Dingusių formų šaknis imame iš bazės, todėl ir jų šaltinio įrašus skaitome iš bazės failų.
            a.srcent = {"+": source_entries(), "-": source_entries(wt)}
        print(report(a, add, rem, new, lost, ef, freq, matas, sem, types, totals, dml, load_vlkk(getattr(a, "vlkk", None))))
        if a.pilna:
            with open(a.pilna, "w", encoding="utf-8") as f:
                f.write(a.full_md + "\n")
        if a.csv:
            with open(a.csv, "w", encoding="utf-8", newline="") as f:
                csv.writer(f).writerows(a.csv_rows)
        if a.sakniu_csv and getattr(a, "root_rows", None):
            with open(a.sakniu_csv, "w", encoding="utf-8", newline="") as f:
                csv.writer(f).writerows(a.root_rows)
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", os.path.join(tmp, "bazė")], cwd=ROOT, capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


def num(n):
    return "" if n is None else str(n)


def general(cw, types, totals, matas_n):
    # Dažnį sudedame per visas pasikeitusias formas, o kiekvieną mažosiomis raidėmis skaičiuojame vieną kartą.
    v = [0] * len(TYPES)
    for w in {x.lower() for x in cw}:
        for i, n in enumerate(types.get(w, ())):
            v[i] += n
    bendr = sum(v[i] for i in GENERAL)
    tot_b = sum(totals[i] for i in GENERAL) or 1
    srcs = sum(1 for i in GENERAL if v[i] >= SOURCE_MIN) + (1 if matas_n else 0)
    return {"bendr": bendr, "dok": v[DOK], "ppm": bendr * 1e6 / tot_b, "ppm_all": sum(v) * 1e6 / (sum(totals) or 1), "sources": srcs}


def facts(key, ws, new, lost, freq, matas, sem, types, totals, dml=None, budget=None, vlkk=None):
    # Vieno įrašo įrodymai skaičiuojami tik pasikeitusioms formoms, nes kitas formas vis tiek priima kiti įrašai.
    f = (lambda w: freq.get(w.lower(), 0)) if freq is not None else (lambda w: None)
    changed = set(new if key[0] == "+" else lost)
    cw = [w for w in ws if w in changed]
    d = {"forms": ws, "total": len(ws), "n": len(cw), "changed": len(cw)}
    d["blkt"] = sum(f(w) for w in cw) if freq is not None else None
    d["blkt_changed"] = d["blkt"]
    d["seen"] = sum(1 for w in cw if f(w)) if freq is not None else None
    d["matas"] = sum(1 for w in cw if w.lower() in matas) if matas is not None else None
    d["sem"] = sum(1 for w in cw if w in sem) if sem is not None else None
    d["dml6"] = sum(1 for w in cw if w in dml["forms"]) if dml is not None else None
    d["dml6_stem"] = stem_of(key[1]) in dml["stems"] if dml is not None else None
    d["stem_lost"] = stem_of(key[1]) in changed
    d["where"] = where(ws, types, totals) if types is not None else None
    d.update(general(cw, types, totals, d["matas"]) if types is not None and totals else {"ppm": None})
    # Forma laikoma esama, kai ją priima DLKŽ6, turi MATAS arba ji pasitaiko BLKT.
    d["unknown"] = sum(1 for w in cw if not (dml is not None and w in dml["forms"]) and not (matas is not None and w.lower() in matas) and not f(w))
    d["vlkk"] = vlkk.get(stem_of(key[1]).lower()) if vlkk else None
    d["top"] = sorted(ws, key=lambda w: -(f(w) or 0))[:4]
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
            # Kaip spellcheck-bench: forma, kurią turi MATAS, yra tikras žodis, ne klaida.
            if nb and f(w) < 50 and nb[0] not in own and (matas is None or w.lower() not in matas):
                d["risky"].append((w, f(w), nb[0], nb[1], dml is not None and w in dml["forms"]))
        d["risky"].sort(key=lambda x: -x[3])
    return d


def hide_cost(d):
    # BLKT nerasta forma vis tiek gali paslėpti klaidą, todėl ji kainuoja bent vieną pavartojimą.
    return sum(max(r[1], 1) for r in d["risky"])


def too_costly(cost, d):
    # Klaidingas įspėjimas pigesnis už praleistą klaidą, todėl kaina lyginama su trečdaliu naudos, kaip ir rankinėje peržiūroje.
    return bool(cost) and 3 * cost >= (d["blkt"] or 0)


def known(d):
    # Kalibruota: tikrų įrašų MATAS turi 79 %, Semantika priima 97 %, o dirbtinių klaidų mažiau nei 1 %.
    return (d["matas"] or 0) > 0 or (d["sem"] is not None and d["n"] and d["sem"] * 4 >= d["n"])


REASONS = {
    "nėra formų": "įrašas neduoda nė vienos formos; patikrinkite žymes.",
    "slepia daugiau, nei duoda": "formos, kurios gali būti dažno žodžio klaidos, BLKT pasitaiko ne rečiau nei trečdalis visų įrašo formų, o MATAS ir Semantika žodžio nepatvirtina.",
    "slepia, bet žinomas": "formos, kurios gali būti dažno žodžio klaidos, BLKT pasitaiko ne rečiau nei trečdalis visų įrašo formų, bet MATAS ar Semantika žodį turi; spręskite pagal kontekstą.",
    "dingsta esami žodžiai": "su šiuo įrašu žodyno surinkimas kitaip skaido esamus žodžius, o jų dingstančios formos BLKT pasitaiko ne rečiau nei trečdalis įrašo formų.",
    "nėra BLKT": "BLKT dažnių nėra, todėl botas nesiūlo.",
    "paieška nebaigta": "slepiamų klaidų paieška pasiekė laiko ar formų ribą prieš šį įrašą.",
    "trūksta žodynų": "sprendimui reikia MATAS, Semantikos ar DLKŽ6, bet jie neįkelti.",
    "nieko nekeičia": "visas formas jau priima kiti įrašai, todėl įrašas perteklinis.",
    "DLKŽ žodis": "DLKŽ6 žodynas šaknį priima; DLKŽ žodžius pridedame be dažnio ribų.",
    "DLKŽ žodis, nežinomos formos": "DLKŽ6 šaknį priima, bet daugiau nei ketvirtadalio formų neturi nei DLKŽ6, nei MATAS, nei BLKT; patikrinkite žymes.",
    "DLKŽ žodis, slepia klaidas": "DLKŽ6 šaknį priima, bet DLKŽ6 neturimos formos slepia dažnų žodžių klaidas, o jų BLKT ne mažiau nei trečdalis naudos; patikrinkite žymes.",
    "dažnas": f"formos bendrinėje kalboje (BLKT be dokumentų) pasitaiko ≥ {PPM_FREQUENT:g} ppm.",
    "vartojamas keliuose šaltiniuose": f"≥ {PPM_USED:g} ppm bendrinėje kalboje ir bent dvi tekstų rūšys (kiekvienoje ≥ {SOURCE_MIN}) arba rūšis ir MATAS.",
    "srities žodis": f"≥ {PPM_USED:g} ppm visame BLKT, bet daugiau nei pusė pavartojimų yra dokumentuose (teisės ir kanceliarijos tekstuose); tinka srities žodynui.",
    "labai retas": f"bendrinėje kalboje < {PPM_RARE:g} ppm, o DLKŽ6 žodžio neturi.",
    "retas, vienas šaltinis": f"bendrinėje kalboje < {PPM_USED:g} ppm ir tik viena tekstų rūšis ar tekstynas, o DLKŽ6 žodžio neturi.",
    "vartojamas, vienas šaltinis": f"{PPM_USED:g}–{PPM_FREQUENT:g} ppm, bet tik viena tekstų rūšis ar tekstynas; sprendžia žmogus.",
    "retas, keli šaltiniai": f"{PPM_RARE:g}–{PPM_USED:g} ppm, bet keliuose šaltiniuose; sprendžia žmogus.",
    "nėra BLKT rūšių": "BLKT faile nėra tekstų rūšių, todėl bendrinės kalbos dažnio nėra.",
    "niekas nedingsta": "pašalinto įrašo formas vis tiek priima kiti įrašai.",
    "vartojamas žodis": "formos BLKT pasitaiko ≥ 100 kartų arba jas turi MATAS.",
    "DLKŽ6 turi": "DLKŽ6 žodynas šaknį priima; DLKŽ žodžių nešaliname.",
    "slepia klaidas": "žodis beveik nevartojamas (BLKT < 100), DLKŽ6 jo neturi, o jo formos slepia dažnų žodžių klaidas; tokias formas šaliname.",
    "retas, klaidų neslepia": "BLKT < 100 ir klaidų neslepia; tikro žodžio dėl retumo nešaliname, todėl nurodykite, kodėl įrašas klaidingas.",
    "retas, bet žinomas žodis": "žodis retas ir klaidų neslepia, o Semantika jį priima; šalinti nėra naudos.",
    "niekas nesikeičia": "priimamos formos tos pačios (pvz., pakeista žymių tvarka), todėl pakeitimas nekenkia.",
    "taisymas teisingas": "naujos formos BLKT dažnesnės už senas.",
    "taisymas klaidingas": "senos formos BLKT dažnesnės už naujas.",
    "gerina": "šaknis ta pati, keičiasi tik žymos; atsiradusių tikrų formų ir dingusių klaidų BLKT daugiau nei trigubai viršija kainą.",
    "blogina": "šaknis ta pati, keičiasi tik žymos; dingusių tikrų formų ir galimai slepiamų klaidų BLKT ne mažiau nei trečdalis naudos.",
    "nekenkia": "šaknis ta pati, keičiasi tik žymos; vartojamos formos nesikeičia.",
    "daug nepatvirtintų formų": "šaknis ta pati, keičiasi tik žymos; atsirado ≥ 100 formų, kurių šaltiniai neturi, o naudos ir kainos nėra.",
    "maži skaičiai": "šaknis ta pati, keičiasi tik žymos; dingusios tikros formos BLKT nepasitaiko, o kaina < 10 BLKT, todėl skaičiai per maži sprendimui.",
}


def verdict_add(d):
    # Grąžina ženklą, žodį, priežasties raktą (REASONS) ir papildomą tekstą pagal docs/kriterijai-issue.md.
    if not d["total"]:
        return "⚠️", "patikrinti", "nėra formų", ""
    lb = d.get("lost_blkt", 0)
    if lb and too_costly(lb, d):
        ex = ", ".join(f"*{w}*" for w in d["lost_by"][:3])
        return "❌", "atmesti", "dingsta esami žodžiai", f"{ex} (formų {len(d['lost_by'])}, BLKT {lb}, nauda {d['blkt']})"
    if not d["changed"]:
        return "❌", "atmesti", "nieko nekeičia", ""
    # DLKŽ žodį pridedame be dažnio ribų ir nepaisant slepiamų klaidų, jei žymos nekuria nežinomų formų.
    if d.get("dml6_stem"):
        # DLKŽ6 neturima forma, kuri slepia klaidą, rodo klaidingą žymą, nes tikros DLKŽ formos išimtį turi.
        bad = [r for r in d["risky"] if not r[4]]
        if bad and too_costly(sum(max(n, 1) for _, n, _, _, _ in bad), d):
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
        ex = f"*{w}* ({n}) → *{nb}* ({m}); slepiamų formų BLKT {cost}, nauda {d['blkt']}"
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
    ppm = f"({d['ppm']:.3g} ppm, šaltinių {d['sources']})"
    if d["ppm"] >= PPM_FREQUENT:
        return "✅", "priimti", "dažnas", ppm
    if d["ppm"] >= PPM_USED and d["sources"] >= 2:
        return "✅", "priimti", "vartojamas keliuose šaltiniuose", ppm
    if d["ppm_all"] >= PPM_USED and d["dok"] > d["bendr"]:
        return "⚠️", "patikrinti", "srities žodis", f"(dokumentuose {d['dok']}, kitur {d['bendr']})"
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
    if d["blkt"] >= 100 or (d["matas"] or 0) > 0:
        return "❌", "atmesti", "vartojamas žodis", ""
    # Be MATAS ar DLKŽ6 nežinome, ar retas žodis tikras, todėl šalinimo nesiūlome.
    if d["matas"] is None or d["dml6_stem"] is None:
        return "⚠️", "patikrinti", "trūksta žodynų", ""
    # Žodyno tikslas yra praktiškas tikrinimas: retas žodis, kuris slepia dažno žodžio klaidas, daugiau kenkia nei padeda.
    if d["risky"]:
        return "✅", "priimti", "slepia klaidas", ""
    if not d.get("checked", True):
        return "⚠️", "patikrinti", "paieška nebaigta", ""
    if d["sem"]:
        return "❌", "atmesti", "retas, bet žinomas žodis", ""
    # Tikro žodžio dėl retumo nešaliname, o ar įrašas klaidingas, botas nežino.
    return "⚠️", "patikrinti", "retas, klaidų neslepia", ""


def verdict_pair(old, nw):
    # Kai nei sena, nei nauja pusė formų nekeičia (pvz., surikiuotos žymės), tai tvarkymas, o ne perteklinis įrašas.
    if not old["changed"] and not nw["changed"] and nw["total"]:
        return "✅", "priimti", "niekas nesikeičia", ""
    va = verdict_add(nw)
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


COLORS = {"❌": "red", "⚠️": "orange", "✅": "green"}


def colored(text, icon):
    # GitHub komentaras spalvas rodo tik per matematikos žymėjimą, todėl specialius ženklus išvengiame.
    t = re.sub(r"([\\{}$%#&_^~])", r"\\\1", text)
    return f"$\\color{{{COLORS[icon]}}}{{\\textsf{{{t}}}}}$"


def vlkk_text(d):
    # VLKK žyma sprendimo nekeičia: ji tik parodo teiktiną formą, kurią galima įrašyti į REP.
    v = d.get("vlkk")
    if not v:
        return ""
    kind = {"sandara": "didžioji klaida (daryba)", "svetimybe": "didžioji klaida (svetimybė)", "vertinys": "didžioji klaida (vertinys)"}.get(v[0], v[0])
    return f"VLKK: {kind}" + (f", teiktina *{v[1]}* (galima REP)" if v[1] else "")


def ekalba(stem):
    q = urllib.parse.quote(stem)
    return (f"[LKŽ](https://ekalba.lt/lietuviu-kalbos-zodynas/?paieska={q}) · "
            f"[DLKŽ](https://ekalba.lt/dabartines-lietuviu-kalbos-zodynas/?paieska={q})")


UP = "$\\color{green}{\\uparrow}$"
DOWN = "$\\color{red}{\\downarrow}$"


MAX_MATH = 470
# Veiksmažodžių PR turi šimtus tūkstančių formų, o pilna paieška jiems trunka kelias minutes, todėl riba didelė.
RISK_LIMIT = 400000
RISK_SECONDS = 900


def math_count(text):
    return len(re.findall(r"\$[^$\n]+\$", text))


def plain(text):
    # Kai formulių per daug, GitHub jų neatvaizduoja, todėl paliekame tik jų tekstą ir paprastas rodykles.
    def one(m):
        t = m.group(1)
        t = t.replace("\\uparrow", "↑").replace("\\downarrow", "↓").replace("\\ ", " ")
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
    c, g = hid_counts(old, nw)
    if c and not g:
        return marked(-1, f"+{c}")
    if g and not c:
        return marked(1, f"−{g}")
    if g or c:
        return f"+{c} / −{g}"
    return ""


def signals(kind, d, old=None):
    # Rodyklė rodo, ar šaltinis palaiko pakeitimą (žalia) ar jam prieštarauja (raudona); be rodyklės šaltinis sprendimo nelemia.
    s = {"blkt": 0, "matas": 0, "sem": 0, "dml6": 0}
    if kind == "-":
        if not d["changed"]:
            return s
        if d["blkt"] is not None:
            s["blkt"] = -1 if d["blkt"] >= 100 else 1
        # Kiekvienas šaltinis balsuoja: žodžio nebuvimas palaiko pašalinimą, buvimas jam prieštarauja.
        if d["matas"] is not None:
            s["matas"] = -1 if d["matas"] else 1
        if d["dml6_stem"] is not None:
            s["dml6"] = -1 if d["dml6_stem"] else 1
        if d["sem"] is not None:
            s["sem"] = -1 if d["sem"] else 1
        return s
    if d["blkt"] is not None:
        p = d.get("ppm")
        use = 0 if p is None else (1 if p >= PPM_USED else (-1 if p < PPM_RARE else 0))
        s["blkt"] = -1 if d["risky"] and too_costly(hide_cost(d), d) else use
    # Kaip ir šalinant, kiekvienas žodynas balsuoja: formų buvimas palaiko pridėjimą, nebuvimas jam prieštarauja.
    if d["n"]:
        for k in ("matas", "sem", "dml6"):
            if d[k] is not None:
                s[k] = 1 if d[k] else -1
    if kind == "~" and old is not None and d["blkt_changed"] is not None and old["blkt_changed"] is not None:
        o, n = old["blkt_changed"], d["blkt_changed"]
        s["blkt"] = 1 if n >= 10 and n >= 10 * max(o, 1) else (-1 if o >= 10 and o >= 10 * max(n, 1) else 0)
    return s


def marked(v, value):
    # Rodyklė ir reikšmė eina viename matematikos elemente, nes jis nesiskaido į eilutes.
    if not v:
        return value
    # Spalva ir pusjuodis šriftas apima ir rodyklę, ir reikšmę; markdown praryja \\, todėl tarpui naudojamas \\thinspace.
    c, a = ("green", "\\uparrow") if v > 0 else ("red", "\\downarrow")
    # Reikšmė eina per \\text, kad matematika nepridėtų tarpų aplink / ir minusą.
    return f"$\\color{{{c}}}{{{a}\\ \\text{{{value}}}}}$"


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
    for k, d in D.items():
        if d.get("lost_by"):
            f = (lambda x: freq.get(x.lower(), 0)) if freq is not None else (lambda x: 0)
            d["lost_by"].sort(key=lambda x: -f(x))
            d["lost_blkt"] = sum(f(x) for x in d["lost_by"])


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
    d.update({"flags": fx, "g": g, "l": lo, "n": len(g) + len(lo), "changed": len(g) + len(lo), "risky": [],
              "blkt": fx["benefit"], "blkt_changed": None, "lost_blkt": fx["cost"],
              "matas": sum(1 for w in S if S[w]["matas"]) if matas is not None else None,
              "sem": sum(1 for w in S if S[w]["sem"]) if sem_rej is not None else None,
              "dml6": sum(1 for w in S if S[w]["dml6"]) if dml_rej is not None else None})
    return d


def verdict_flags(d):
    fx = d["flags"]
    icon = fx["verdict"][0]
    word = {"✅": "priimti", "❌": "atmesti", "⚠️": "patikrinti"}[icon]
    label = {"pablogėjimas": "blogina", "pagerėjimas": "gerina", "vartojamos formos nesikeičia": "nekenkia"}.get(fx["verdict"][1], "daug nepatvirtintų formų")
    # Kai tikrų formų nedingsta, o kaina maža, ją sudaro tik retų formų triukšmas, todėl sprendžia žmogus.
    if icon == "❌" and not fx["l_real_blkt"] and fx["cost"] < 10:
        icon, word, label = "⚠️", "patikrinti", "maži skaičiai"
    return icon, word, label, f"nauda BLKT {fx['benefit']}, kaina BLKT {fx['cost']}"


PREFIX_RE = re.compile(r"(ne|nebe|be|te|tebe)?(ap|api|at|ati|į|iš|nu|pa|par|per|pra|pri|su|už)?(si)?")


def overall(new, lost, freq, matas, sem_rej, dml_rej=None, checked=None, hmap=None):
    # Tikru žodžiu laikome formą, kurią turi MATAS arba priima Semantika ar DLKŽ6; kitos dingusios formos dažniausiai yra klaidos.
    if freq is None or (matas is None and sem_rej is None and dml_rej is None):
        return None

    def f(w):
        return freq.get(w.lower(), 0)

    def src(w):
        return {"matas": matas is not None and w.lower() in matas, "sem": sem_rej is not None and w not in sem_rej,
                "dml6": dml_rej is not None and w not in dml_rej}

    # Didelio pokyčio žodynais tikriname tik BLKT formas ir imtį, o netikrintų formų BLKT visada 0, todėl nauda nesikeičia.
    if checked is None:
        new_c, new_u, lost_c, lost_u = list(new), [], list(lost), []
    else:
        new_c, new_u = [w for w in new if w in checked], [w for w in new if w not in checked]
        lost_c, lost_u = [w for w in lost if w in checked], [w for w in lost if w not in checked]
    S = {w: src(w) for w in new_c + lost_c}
    real = lambda w: any(S[w].values())  # noqa: E731
    g_real, g_other = [w for w in new_c if real(w)], [w for w in new_c if not real(w)]
    l_real, l_err = [w for w in lost_c if real(w)], [w for w in lost_c if not real(w)]

    def ratio(ws):
        # Netikrintų formų BLKT 0, todėl tikrų dalį jose vertiname pagal patikrintas formas su BLKT 0.
        z = [w for w in ws if not f(w)]
        return sum(1 for w in z if real(w)) / len(z) if z else 0

    rn, rl = ratio(new_c), ratio(lost_c)
    cnt = {"g_real": len(g_real) + round(len(new_u) * rn), "l_real": len(l_real) + round(len(lost_u) * rl)}
    cnt["g_other"] = len(new) - cnt["g_real"]
    cnt["l_err"] = len(lost) - cnt["l_real"]
    hits, hide, hide_n, scale = [], 0.0, 0.0, 0
    if hmap is not None:
        # Visų naujų formų kaimynai jau rasti, o jų šaltiniai patikrinti, todėl skaičius tikslus.
        hits = [(w, f(w)) + hmap[w.lower()] for w in g_other if f(w) < 50 and w.lower() in hmap]
        hide, hide_n = sum(max(n, 1) for _, n, _, _ in hits), len(hits)
    # Be kaimynų rodyklės slepiamų klaidų dažnis skiriasi formoms su BLKT ir be jo, todėl kiekvieną grupę imame ir dauginame atskirai.
    groups = () if hmap is not None else ([w for w in g_other if 0 < f(w) < 50], [w for w in g_other if not f(w)])
    rnd = random.Random(0)
    for grp in groups:
        if not grp:
            continue
        zero = not f(grp[0])
        total = len(grp) + (len(new_u) * (1 - rn) if zero else 0)
        smp = rnd.sample(grp, min(SAMPLE_FORMS, len(grp)))
        h = [(w, f(w)) + nb for w in smp for nb in [neighbour(w, freq)] if nb]
        k = total / len(smp)
        scale = max(scale, k)
        hits += h
        hide += sum(max(n, 1) for _, n, _, _ in h) * k
        hide_n += len(h) * k
    d = {"g_real": g_real, "g_other": g_other, "l_real": l_real, "l_err": l_err, "hits": hits, "scale": scale, "src": S,
         "hide": round(hide), "hide_n": round(hide_n), "cnt": cnt, "est": bool(new_u or lost_u),
         "has": {"matas": matas is not None, "sem": sem_rej is not None, "dml6": dml_rej is not None}}
    d["benefit"] = sum(f(w) for w in g_real) + sum(f(w) for w in l_err)
    d["l_real_blkt"] = sum(f(w) for w in l_real)
    # Dingęs tikras žodis kainuoja bent vieną pavartojimą, nes BLKT jo galėjo tiesiog neužfiksuoti.
    d["cost"] = sum(max(f(w), 1) for w in l_real) + round(len(lost_u) * rl) + d["hide"]
    if d["cost"] and 3 * d["cost"] >= d["benefit"]:
        d["verdict"] = ("❌", "pablogėjimas")
    elif d["benefit"] or d["cost"]:
        d["verdict"] = ("✅", "pagerėjimas")
    elif cnt["g_other"] >= 100:
        # Daug naujų formų, kurių niekas nepatvirtina, gali būti šiukšlės kaip įtinti, todėl sprendžia žmogus.
        d["verdict"] = ("⚠️", "daug nepatvirtintų naujų formų")
    else:
        d["verdict"] = ("✅", "vartojamos formos nesikeičia")
    return d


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
            yn = lambda k: ("taip" if s[k] else "ne") if d["has"][k] else ""  # noqa: E731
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
    srt = lambda ws: ", ".join(sorted(ws, key=lambda w: (-freq.get(w.lower(), 0), w))[:6])  # noqa: E731
    body = []
    for r, g in groups.items():
        stems_ = {x.split("/")[0] for x in r.split()}
        src = "; ".join(dict.fromkeys(e for k in sorted(g["kinds"]) for s in sorted(stems_) for e in srcent.get(k, {}).get(s, [])))
        body.append([r, src, len(g["+"]), len(g["-"]), g["real+"], g["real-"], g["err-"], srt(g["+"]), srt(g["-"])])
    body.sort(key=lambda x: -(x[4] + x[5] + x[6]))
    return rows, head + body


def overall_lines(d, freq, run_url=None, roots_link=None):
    def f(w):
        return freq.get(w.lower(), 0)

    def ex(ws):
        return ", ".join(sorted(ws, key=lambda w: (-f(w), w))[:8])

    def s(ws):
        return sum(f(w) for w in ws)

    def cell(v, value):
        # Rodyklė ir skaičius eina vienoje formulėje kaip įrašų lentelėje, o trumpas ~ vietoj žodžio neleidžia atsirasti slinkties juostai.
        value = str(value)
        if not value.startswith("~"):
            return marked(v, value)
        # Matematikos tekste ~ yra tarpas, todėl apytikrį skaičių žymime {\sim}: skliaustai neleidžia tarpų aplink jį.
        c, a = ("green", "\\uparrow") if v > 0 else ("red", "\\downarrow")
        return f"$\\color{{{c}}}{{{a}\\ {{\\sim}}\\text{{{value[1:]}}}}}$"

    def n(k):
        # Kai dalis formų netikrinta, skaičius apytikris, todėl žymimas ~.
        return ("~" if d.get("est") else "") + str(d["cnt"][k])

    icon, word = d["verdict"]
    # Nuoroda veda į šaknų CSV, nes dingusias tikras formas žmogus tikrina pagal įrašus su žymomis.
    lost_label = f"[dingo tikrų žodžių formų]({roots_link})" if roots_link else "dingo tikrų žodžių formų"
    if d["cost"]:
        q = d["benefit"] / d["cost"]
        ratio = f"{q:.0f}" if q >= 10 else f"{q:.1f}".replace(".", ",")
        ratio = f"Nauda / kaina {ratio} : 1 (❌, kai mažiau nei 3 : 1)."
    else:
        ratio = "Kainos nėra."
    L = ["### Bendras žodyno pokytis", "",
         f"{colored(icon.replace(chr(0xFE0F), '') + ' ' + word, icon)} {ratio}", "",
         f"- Nauda BLKT {marked(1 if d['benefit'] else 0, str(d['benefit']))}: naujos tikrų žodžių formos ir vėl žymimos klaidos.",
         f"- Kaina BLKT {marked(-1 if d['cost'] else 0, str(d['cost']))}: dingusios tikrų žodžių formos ir naujos formos, kurios gali paslėpti dažno žodžio klaidą.", "",
         "| Pokytis | Formų | BLKT | Pavyzdžiai |", "|---|---|---|---|",
         f"| ➕ atsirado tikrų žodžių formų | {n('g_real')} | {cell(1 if s(d['g_real']) else 0, s(d['g_real']))} | {ex(d['g_real'])} |",
         f"| ➕ atsirado formų, kurių šaltiniai neturi (dažniausiai tikros retos formos) | {n('g_other')} | {s(d['g_other'])} | {ex(d['g_other'])} |",
         f"| ➖ {lost_label} | {n('l_real')} | {cell(-1 if s(d['l_real']) else 0, s(d['l_real']))} | {ex(d['l_real'])} |",
         f"| ➖ dingo formų, kurių šaltiniai neturi (dažniausiai klaidos) | {n('l_err')} | {cell(1 if s(d['l_err']) else 0, s(d['l_err']))} | {ex(d['l_err'])} |"]
    if d["hits"]:
        hx = ", ".join(f"*{w}* → *{nb}*" for w, _, nb, _ in sorted(d["hits"], key=lambda x: -x[3])[:6])
        approx = "" if d["scale"] <= 1 else "~"
        L.append(f"| ⚠️ naujos formos gali paslėpti klaidą | {approx}{d['hide_n']} | {cell(-1 if d['hide'] else 0, approx + str(d['hide']))} | {hx} |")
    note = " Nuoroda prie dingusių tikrų formų atsisiunčia *saknys.csv*: visos pasikeitusios formos, sugrupuotos pagal šaknį su žymomis ir šaltinio įrašais." if roots_link else ""
    L += ["", f"Rodyklės: {UP} pokytis gerina žodyną, {DOWN} blogina, be rodyklės: verdikto nelemia. *~*: apytikriai, pagal atsitiktinę imtį.{note}", ""]
    L += size_lines(d.get("size"))
    return L


def size_lines(sz):
    if not sz:
        return []

    def dec(x, n):
        return f"{x:,.{n}f}".replace(",", " ").replace(".", ",")

    def pct(a, b):
        return f"{'+' if b >= a else '−'}{dec(abs(b - a) * 100 / a, 0)} %" if a else ""

    rows = [("Formos", 1, 0, "forms"), ("Šaknys (.dic eilutės)", 1, 0, "roots"),
            (".dic failas, MB", 1e6, 2, "dic"), ("Hunspell atmintis, MB", 1e6, 1, "mem")]
    L = ["#### 📦 Žodyno dydis", "", "| | Prieš | Po | Pokytis | Pokytis % |", "|---|--:|--:|--:|--:|"]
    for name, div, n, k in rows:
        b, h = sz.get(k) or (None, None)
        if b is None or h is None:
            continue
        diff = dec(abs(h - b) / div, n)
        L.append(f"| {name} | {dec(b / div, n)} | {dec(h / div, n)} | {'+' if h >= b else '−'}{diff} | {pct(b, h)} |")
    return L + ["", "Formos: visos skirtingos unmunch formos. Hunspell atmintis: didžiausia proceso atmintis, kai jis įkelia žodyną.", ""]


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
    budget = {"n": getattr(a, "risk_limit", RISK_LIMIT), "until": time.time() + getattr(a, "risk_seconds", RISK_SECONDS), "cut": False}
    # Paieškos riba bendra, todėl mažus įrašus tikriname pirmus: didelės veiksmažodžių šeimos neturi suvalgyti visos ribos.
    D = {k: facts(k, ws, new, lost, freq, matas, sem, types, totals, dml, budget, vlkk) for k, ws in sorted(ef.items(), key=lambda kv: len(kv[1]))}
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
            v = verdict_flags(fd)
            flag_rows.append(fd)
            # BLKT langelis spalvina naudą ir kainą atskirai, todėl bendro balso šiai eilutei nededame.
            rows.append((v, f"{box('-', r)} → {box('+', x)}", fd, None, "", {"blkt": 0, "matas": 0, "sem": 0, "dml6": 0}, x, ("ž", r)))
            continue
        if old["changed"] and not nw["changed"]:
            # Naujas įrašas tik atima formas, todėl skiltys rodo dingusias formas kaip pašalinimo eilutėje.
            rows.append((verdict_pair(old, nw), f"{box('-', r)} → {box('+', x)}", old, None, hidden(old, nw), signals("-", old), x, ("~", r)))
            continue
        rows.append((verdict_pair(old, nw), f"{box('-', r)} → {box('+', x)}", nw, old, hidden(old, nw), signals("~", nw, old), x, ("~", r)))
    for k in D:
        if k in paired:
            continue
        if k[0] == "+":
            rows.append((verdict_add(D[k]), link('+', k[1]), D[k], None, hidden(None, D[k]), signals("+", D[k]), k[1], ("+", k[1])))
        else:
            rows.append((verdict_rem(D[k]), link('-', k[1]), D[k], None, hidden(D[k], None), signals("-", D[k]), k[1], ("-", k[1])))
    order = {"❌": 0, "⚠️": 1, "✅": 2}
    # Rizikingiausi įrašai eina pirmi, nes netilpusi lentelės dalis komentare nerodoma.
    rows.sort(key=lambda x: (order[x[0][0]], -risk_ratio(x[2]), -(x[2]["blkt"] or 0)))
    a.csv_rows = [["veiksmas", "įrašas", "naujas įrašas", "sprendimas", "priežastis", "slepia", "atidengia", "formų", "BLKT", "BLKT buvo", "MATAS", "Semantika", "DLKŽ6", "DLKŽ6 šaknis", "kaina",
                   "bendrinė ppm", "dokumentuose", "šaltinių", "VLKK"]]
    for (icon, word, label, extra), what, d, old, hid, sg, entry, (kind, first) in rows:
        # Taisymo eilutė be senojo įrašo yra tik formų pašalinimas, todėl jos formos atidengia klaidas.
        c, g = hid_counts(old, d) if kind == "~" and old else (hid_counts(None, d) if kind == "+" else hid_counts(d, None))
        a.csv_rows.append([kind, first, entry if kind in ("~", "ž") else "", word, label, c, g, d["n"], d["blkt"], old["blkt"] if old else "",
                           d["matas"], d["sem"], d["dml6"], d["dml6_stem"], d["flags"]["cost"] if d.get("flags") else "",
                           f"{d['ppm']:.4g}" if d.get("ppm") is not None else "", d.get("dok", ""), d.get("sources", ""), vlkk_text(d)])
    a.full_md, table, head_len, shown = None, [], 0, 0
    cnt = collections.Counter(r[0][0] for r in rows)
    ov = overall(new, lost, freq, matas, getattr(a, "sem_rej", None), getattr(a, "dml_rej", None), getattr(a, "checked", None), getattr(a, "hmap", None)) if (new or lost) else None
    if ov:
        ov["size"] = getattr(a, "size", None)
    _, a.root_rows = overall_rows(ov, freq, getattr(a, "roots", None), getattr(a, "dicfl", None), getattr(a, "srcent", None)) if ov else (None, None)
    if rows:
        # Įrašų sprendimai ir bendras pokytis gali skirtis, todėl antraštėje rodome abu.
        tot = f" Bendras žodyno pokytis: **{ov['verdict'][0]} {ov['verdict'][1]}**." if ov else ""
        L.append(f"**Siūlymas: ✅ priimti {cnt['✅']}, ⚠️ patikrinti {cnt['⚠️']}, ❌ atmesti {cnt['❌']}.**{tot} Botas tik siūlo; sprendžia žmogus.")
        if cnt["⚠️"]:
            L.append(f"Jūsų sprendimo reikia {cnt['⚠️']} įrašams (⚠️).")
    elif ov:
        # Kai įrašų siūlymų nėra (pvz., pakeistas žodyno surinkimas ar .aff), sprendimą rodo bendras formų įvertinimas.
        why = "Įrašai nesikeitė" if not add and not rem else "Įrašų per daug, kad būtų vertinami po vieną"
        L.append(f"**Siūlymas: {ov['verdict'][0]} {ov['verdict'][1]}.** {why}, todėl vertinamos visos pasikeitusios formos. Botas tik siūlo; sprendžia žmogus.")
    L += ["", f"Bazė `{a.base[:12]}`. Įrašų pridėta {len(add) - len(flag_pairs)}, pašalinta {len(rem) - len(flag_pairs)}{f', pakeistos žymos {len(flag_pairs)}' if flag_pairs else ''}; priimamų formų atsirado {len(new)}, dingo {len(lost)}. Šaltiniai: {', '.join(src)}.", ""]
    if ov:
        # Artefakto adresas žinomas tik po įkėlimo, todėl workflow pakeičia šią žymę tikru adresu.
        L += overall_lines(ov, freq, getattr(a, "run_url", None), "SAKNYS_URL" if getattr(a, "sakniu_csv", None) else None)
    cut = len(add) > MAX_ENTRIES or len(rem) > MAX_ENTRIES
    run_url = getattr(a, "run_url", None)
    full = f"[visa ataskaita ir CSV]({run_url})" if run_url else "visa ataskaita darbo santraukoje"
    if cut:
        L += [f"⚠️ Įrašų daugiau nei {MAX_ENTRIES}, todėl siūlymų kiekvienam įrašui nėra; žemiau tik formų pokyčiai. Tokį PR verta skaidyti.", ""]
        if freq is not None and new:
            hm = getattr(a, "hmap", None) or hide_map(new, freq)
            hits = [(w, freq.get(w.lower(), 0)) + hm[w.lower()] for w in new if w.lower() in hm and (matas is None or w.lower() not in matas)]
            L += [f"Slepiamos klaidos: iš {len(new)} naujų formų {len(hits)} gali paslėpti dažno žodžio klaidą."
                  + (" Pvz.: " + ", ".join(f"*{w}* → *{nb}*" for w, _, nb, _ in sorted(hits, key=lambda x: -x[3])[:10]) if hits else ""), ""]
    if not new and not lost and not D:
        L.append("Priimamų formų aibė nepasikeitė.")
        a.full_md = "\n".join(L)
        return a.full_md
    used = []
    frows = [r for r in rows if r[7][0] == "ž"]
    mrows = [r for r in rows if r[7][0] != "ž"]
    if frows:
        # Žymų keitimas ir prideda, ir atima formas, todėl jam atskira lentelė be šaltinių stulpelių, kurie čia nieko nesako.
        L += ["Žymų keitimas: šaknis ta pati, keičiasi tik žymos.", "",
              "| Įrašas | Sprendimas | Atsirado formų | Dingo formų | Nauda BLKT | Kaina BLKT | Kodėl |", "|---|---|---|---|---|---|---|"]
        for (icon, word, label, extra), what, d, old, hid, sg, entry, _ in frows:
            fx = d["flags"]
            t = "~" if fx.get("est") else ""
            if label not in used:
                used.append(label)
            word = colored(icon.replace("\N{VARIATION SELECTOR-16}", "") + " " + word, icon)
            why = colored(label, icon) + ": " + ekalba(stem_of(entry))
            L.append(f"| {what} | {word} | {len(d['g'])} (tikrų {t}{fx['cnt']['g_real']}) | {len(d['l'])} (tikrų {t}{fx['cnt']['l_real']}) | "
                     f"{marked(1 if fx['benefit'] else 0, str(fx['benefit']))} | {marked(-1 if fx['cost'] else 0, str(fx['cost']))} | {why} |")
        L += ["", "Įrašui priskiriamos ir kitų įrašų formos, kurių galas yra jo forma (pvz., nebe|at|pažino → pažino). "
              "Tikros formos: jas turi MATAS arba priima Semantika ar DLKŽ6. "
              f"Nauda {UP}: naujų tikrų formų ir dingusių klaidų BLKT; kaina {DOWN}: dingusių tikrų formų ir galimai slepiamų klaidų BLKT.", ""]
    if mrows:
        hdr = "| Įrašas | Sprendimas | Slepia | Formų | BLKT | MATAS | Semantika |" + (" DLKŽ6 |" if dml is not None else "") + " Kodėl |"
        L += [hdr, "|" + "---|" * (hdr.count("|") - 1)]
        head_len = len(L)
        for (icon, word, label, extra), what, d, old, hid, sg, entry, _ in mrows:
            n = d["n"]
            formu = str(n)
            blkt, was = num(d["blkt"]), ""
            # Sena reikšmė eina už formulės, nes ilga formulė siauroje skiltyje gauna slinkties juostą.
            if old is not None and d["blkt_changed"] is not None:
                blkt, was = str(d["blkt_changed"]), f" (buvo {old['blkt_changed']})"
            if label not in used:
                used.append(label)
            why = colored(label, icon) + (" " + extra if extra else "")
            if vlkk_text(d):
                why += "; " + vlkk_text(d)
            why += ": " + ekalba(stem_of(entry))
            # GitHub emoji žymę ⚠️ įterpia ir į matematiką, todėl naudojame paprastą simbolį be emoji varianto.
            word = colored(icon.replace("\N{VARIATION SELECTOR-16}", "") + " " + word, icon)
            m = f"{d['matas']}/{n}" if d["matas"] is not None else ""
            s = f"{d['sem']}/{n}" if d["sem"] is not None else ""
            dm = ""
            if dml is not None:
                dm = f" {marked(sg['dml6'], str(d['dml6']) + '/' + str(n))} |"
            L.append(f"| {what} | {word} | {hid} | {formu} | {marked(sg['blkt'], blkt)}{was} | {marked(sg['matas'], m)} | {marked(sg['sem'], s)} |{dm} {why} |")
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
            L += ["", f"⚠️ Lentelė netilpo į komentarą: parodyta {shown} iš {len(mrows)} įrašų, pirmiausia ❌ ir ⚠️. "
                  f"Nerodyta: ✅ {rest['✅']}, ⚠️ {rest['⚠️']}, ❌ {rest['❌']}; {full}."]
        if budget["cut"]:
            L += ["", f"⚠️ Slepiamų klaidų paieška sustojo po {getattr(a, 'risk_limit', RISK_LIMIT)} formų, todėl dalies įrašų stulpelis *Slepia* neišsamus."]
        reasons = [f"- **{u}**: {REASONS[u]}" for u in used if u in REASONS]
        L += ["", f"Rodyklės: {UP} šaltinis palaiko pakeitimą, {DOWN} prieštarauja, be rodyklės: sprendimo nelemia. "
              f"*Slepia*: {DOWN} +N: tiek formų paslėps dažno žodžio klaidą, {UP} −N: tiek klaidų Hunspell vėl pažymės. "
              "*BLKT*: kiek kartų įrašo formos pasitaiko BLKT (taisymui: nauja ir sena reikšmė). "
              "MATAS, Semantika ir DLKŽ6 rodo, kiek įrašo formų jie turi."]
    if rows:
        reasons = [f"- **{u}**: {REASONS[u]}" for u in used if u in REASONS]
        L += ["", "<details><summary>Ką reiškia priežastys</summary>", ""] + reasons + ["", "</details>"]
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
                else "Šios formos pasikeitė ne dėl pačių pakeistų įrašų formų. Patikrinkite, ar tai norima.")
        L += ["", "### ⚠️ Kiti pokyčiai", "", note, ""]
        for title, ws in (("Atsirado", other_new), ("Dingo", other_lost)):
            if ws:
                f = (lambda w: freq.get(w.lower(), 0)) if freq is not None else (lambda w: 0)
                blkt = sum(f(w) for w in ws) if freq is not None else None
                ex = ", ".join(sorted(ws, key=lambda w: (-f(w), w))[:8])
                L.append(f"- {title} formų: {len(ws)} (BLKT {num(blkt)}), pvz.: {ex}")
    risky = [(k[1], r) for k, d in D.items() if k[0] == "+" for r in d["risky"]]
    if risky:
        L += ["", "<details><summary>Formos, kurios gali paslėpti dažno žodžio klaidą</summary>", "",
              "| Įrašas | Nauja forma | BLKT | Dažnas žodis | BLKT |", "|---|---|---|---|---|"]
        for e, (w, n, nb, m, *_) in sorted(risky, key=lambda x: -x[1][3])[:a.rows]:
            L.append(f"| `{e}` | {w} | {num(n)} | {nb} | {num(m)} |")
        L += ["", "</details>"]
    if D and types is not None:
        L += ["", "<details><summary>Kur vartojama ir dažniausios formos</summary>", "",
              "| Įrašas | Daugiausia | Būdingiausia | Dažniausios formos |", "|---|---|---|---|"]
        for k, d in sorted(D.items(), key=lambda kv: (kv[0][0], -(kv[1]["blkt"] or 0)))[:a.rows]:
            w1, w2 = d["where"] or ("", "")
            L.append(f"| {'+' if k[0] == '+' else '−'} `{k[1]}` | {w1} | {w2} | {', '.join(d['top'])} |")
        L += ["", "</details>"]
    L += ["", "<details><summary>Kaip botas siūlo</summary>", "",
          "- Dažnis (ppm) skaičiuojamas bendrinei kalbai: BLKT be dokumentų (teisės ir kanceliarijos tekstų), visas pasikeitusias įrašo formas sudėjus.",
          f"- Pridėti: ✅ DLKŽ žodis (šaknį priima DLKŽ6) be dažnio ribų, jei ≥ ¾ formų yra DLKŽ6, MATAS ar BLKT, o DLKŽ6 neturimos formos neslepia klaidų; ✅, kai ≥ {PPM_FREQUENT:g} ppm arba ≥ {PPM_USED:g} ppm keliuose šaltiniuose. ❌, kai < {PPM_RARE:g} ppm, kai < {PPM_USED:g} ppm viename šaltinyje, kai įrašas nieko nekeičia, kai slepiamų klaidų ar dingstančių esamų žodžių BLKT ne mažiau nei trečdalis naudos. ⚠️, kai žodis dažnas tik dokumentuose (srities žodynas) ar kitais ribiniais atvejais.",
          "- VLKK neteiktinas žodis nėra atmetimo priežastis: ataskaita tik parodo VLKK žymą ir teiktiną formą, kurią galima įrašyti į REP.",
          "- Pašalinti: ❌, kai šaknį priima DLKŽ6, formos vartojamos (BLKT ≥ 100), jas turi MATAS arba retą žodį priima Semantika. ✅, kai retas žodis slepia dažnų žodžių klaidas. Kitaip ⚠️: tikro žodžio dėl retumo nešaliname.",
          "- Taisyti (šaknys skiriasi ≤ 2 raidėmis, o trumpos iki 4 raidžių ≤ 1): ✅, kai naujos formos BLKT dažnesnės už senas; kitaip ❌.",
          "- Keisti žymas (šaknis ta pati): įrašui priskiriamos ir kitų įrašų formos, kurių galas yra jo forma (pvz., nebe|at|pažino → pažino). Jos vertinamos kaip bendras pokytis: ❌, kai kaina×3 ≥ naudai. Jei dingusios tikros formos BLKT nepasitaiko, o kaina < 10, vietoj ❌ ⚠️.",
          "- Visi skaičiai skaičiuojami tik toms formoms, kurias įrašas prideda arba atima.",
          "- Slepiama klaida: forma, kuri BLKT pasitaiko < 50 kartų ir kurios MATAS neturi, o per vieną raidės pakeitimą arba skirtingais diakritikais nuo jos yra žodis, kuris pasitaiko ≥ 1000 kartų ir ≥ 100 kartų dažniau.",
          "- Bendras žodyno pokytis: vertinamos visos atsiradusios ir dingusios formos. Tikra forma: ją turi MATAS arba priima Semantika ar DLKŽ6. Nauda: naujų tikrų formų ir dingusių nepatvirtintų formų BLKT. Kaina: dingusių tikrų formų BLKT (kiekviena bent 1) ir naujų formų, kurios gali paslėpti klaidą, BLKT. ❌, kai kaina×3 ≥ naudai; kitaip ✅. Jei naudos ir kainos nėra, bet atsirado ≥ 100 nepatvirtintų formų, ⚠️. Kai įrašai nesikeičia, šis verdiktas yra pagrindinis siūlymas.",
          "", "</details>"]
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
        out = b[:57000].decode("utf-8", "ignore").rsplit("\n", 1)[0]
        out += "\n\n</details>" * max(0, out.count("<details>") - out.count("</details>"))
        out += "\n\n⚠️ Ataskaita sutrumpinta, nes netilpo į GitHub komentarą; visa ataskaita yra CI darbo santraukoje."
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    f = s.add_parser("failai", help="patikrina žodyno failus ir kontrolinius žodžius")
    f.add_argument("--baze", dest="base", default="", help="bazinė versija; klaida tik dėl naujų problemų")
    c = s.add_parser("pakeitimai", help="parašo pakeistų įrašų ataskaitą PR komentarui")
    c.add_argument("--baze", dest="base", required=True)
    c.add_argument("--blkt", help="BLKT dažnių failas (žodis TAB skaičius, gali būti .gz)")
    c.add_argument("--matas", help="MATAS CoNLL-U .zip arba formų sąrašas (forma TAB dažnis, gali būti .gz)")
    c.add_argument("--semantika", help="Hunspell žodyno kelias be plėtinio, pvz. .../lt_LT")
    c.add_argument("--dml6", help="DLKŽ6 Hunspell žodyno kelias be plėtinio, pvz. .../lt_LT_DML6")
    c.add_argument("--vlkk", help="VLKK neteiktinų žodžių lentelė neteiktini.tsv.gz (rinkinys andriusval/vlkk-language-errors)")
    c.add_argument("--pr-url", dest="pr_url", help="PR adresas, kad įrašai būtų nuorodos į jų eilutes")
    c.add_argument("--head", help="PR šakos versija, kad nuorodų eilutės sutaptų su „Files changed“")
    c.add_argument("--run-url", dest="run_url", help="CI darbo adresas, kur yra visa ataskaita ir CSV")
    c.add_argument("--pilna", help="kur įrašyti visą ataskaitą (darbo santraukai)")
    c.add_argument("--csv", help="kur įrašyti visų įrašų CSV")
    c.add_argument("--podelis", help="katalogas, kuriame vietiniai paleidimai laiko žodynų formas (CI jo nenaudoja)")
    c.add_argument("--sakniu-csv", dest="sakniu_csv", help="kur įrašyti pasikeitusias formas, sugrupuotas pagal šaknį su žymomis")
    c.add_argument("--risk-seconds", dest="risk_seconds", type=int, default=RISK_SECONDS)
    c.add_argument("--rows", type=int, default=40)
    c.add_argument("--risk-limit", type=int, default=RISK_LIMIT)
    a = p.parse_args()
    sys.exit(cmd_files(a) if a.cmd == "failai" else cmd_changes(a))


if __name__ == "__main__":
    main()
