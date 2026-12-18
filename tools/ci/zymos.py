#!/usr/bin/env python3
import argparse
import collections
import concurrent.futures
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DICTS = ["lietuviu." + x for x in ["zodziai", "jargon", "vardai", "veiksmazodziai", "ivpk", "ivairus", "teise"]]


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
ENV = dict(os.environ, LC_ALL="C.UTF-8")
ANALOGS = 6
JOBS = max(1, min(8, os.cpu_count() or 1))
MIN_SUFFIX = 2
# Neužfiksuota forma beveik nieko nekainuoja, bet tarp dviejų variantų laimi tas, kuris kuria mažiau tuščių formų.
EMPTY_COST = 0.01
# DLKŽ6 priima ir nevartojamas ne- formas, todėl jo patvirtinimas tik šiek tiek atsveria tuščių formų kainą.
DML_WEIGHT = 0.05
# Pakeistas ne- variantas laimi tik pridėjęs kelias rastas formas, nes be tekstynų įrodymo N lemia analogų įprotis.
TOGGLE_COST = 4
# Ne daiktavardžio N sprendžia šaltinių ne- formos, todėl pakeitimui užtenka mažesnio pranašumo.
ADJ_TOGGLE_COST = 1.5
# Analogų balsai tik išskiria beveik lygius variantus, nes tekstynų įrodymas svarbesnis už įprotį.
VOTE = 0.1
# Forma rasta, kai ją turi du tekstynai arba vienas bent 20 kartų, nes pavienės vietos gali būti OCR ar rašybos klaidos.
MIN_SEEN = 20
MIN_SOURCES = 2
# Kai DLKŽ6 lemą turi, bet formos neturi, rasta forma dažniausiai yra nenorminė (pvz., daugiskaitinio žodžio vienaskaita), todėl ji verta mažiau.
NONNORM_WEIGHT = 0.25


def run(cmd, inp):
    r = subprocess.run(cmd, input=inp, capture_output=True, text=True, env=ENV, check=False)
    if r.returncode:
        # Nepavykęs Hunspell grąžina tuščią išvestį, kuri atrodytų kaip „viskas priimta“, todėl gedimą pranešame ir grąžiname None.
        print(f"įspėjimas: {' '.join(cmd[:5])}: {r.stderr.strip()[-200:]}", file=sys.stderr)
        return None
    return r.stdout


def our_entries(root=ROOT):
    out, main = [], set()
    # IVPK sąrašas kartoja kitų failų žodžius su kita žymių tvarka, todėl iš jo imame tik tų failų neturimus žodžius.
    for fn in [d for d in DICTS if d != "lietuviu.ivpk"] + ["lietuviu.ivpk"]:
        p = os.path.join(root, fn)
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                e = line.split("#")[0].strip()
                if not e:
                    continue
                h = e.partition("/")[0]
                if fn == "lietuviu.ivpk" and h in main:
                    continue
                if fn != "lietuviu.ivpk":
                    main.add(h)
                out.append(e)
    return list(dict.fromkeys(out))


def source_flags(prefix):
    # Žymų numeriai yra AF sąrašo indeksai, todėl juos verčiame į tikrąsias žymes, kad būtų galima lyginti žodžius.
    af = []
    with open(prefix + ".aff", encoding="utf-8", errors="replace") as f:
        rows = [line.split() for line in f if line.startswith("AF ")]
    if rows:
        af = [r[1] for r in rows[1:] if len(r) > 1] if len(rows[0]) > 1 and rows[0][1].isdigit() else [r[1] for r in rows if len(r) > 1]
    flags = collections.defaultdict(set)
    with open(prefix + ".dic", encoding="utf-8", errors="replace") as f:
        next(f, None)
        for line in f:
            s, _, fl = line.split("\t")[0].strip().partition("/")
            if s:
                if fl.isdigit() and af and 0 < int(fl) <= len(af):
                    fl = af[int(fl) - 1]
                flags[s].add(fl)
    return flags


def stems(prefix, words):
    words = list(words)
    # Hunspell naudoja vieną branduolį, todėl didelį formų sąrašą skaidome į dalis ir tikriname lygiagrečiai.
    parts = [words[i::JOBS] for i in range(JOBS)] if len(words) > 20000 else [words]
    res = collections.defaultdict(set)
    with concurrent.futures.ThreadPoolExecutor(len(parts)) as ex:
        outs = list(ex.map(lambda ws: run(["hunspell", "-i", "UTF-8", "-d", prefix, "-s"], "\n".join(ws) + "\n"), parts))
    # Be visų dalių lemų rezultatas būtų neišsamus, todėl gedimas grąžina None, kad jis nepatektų į podėlį.
    if any(out is None for out in outs):
        return None
    for out in outs:
        for line in out.splitlines():
            p = line.split()
            if len(p) == 2:
                res[p[0]].add(p[1])
    return res


def cache_dir():
    return os.environ.get("ZYMOS_PODELIS") or os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "ispell-lt-zymos")


def cached_stems(prefix, words):
    # Mūsų antraščių lemos keičiasi tik su šaltinio žodynu, todėl jas laikome podėlyje ir skaičiuojame tik naujas antraštes.
    h = hashlib.sha256()
    for ext in (".dic", ".aff"):
        with open(prefix + ext, "rb") as f:
            h.update(f.read())
    path = os.path.join(cache_dir(), h.hexdigest()[:16] + ".json.gz")
    known = {}
    if os.path.exists(path):
        try:
            with gzip.open(path, "rt", encoding="utf-8") as f:
                known = json.load(f)
        except (OSError, ValueError):
            known = {}
    new = [w for w in words if w not in known]
    if new:
        got = stems(prefix, new)
        if got is None:
            return {w: set(known[w]) for w in words if known.get(w)}
        for w in new:
            known[w] = sorted(got.get(w, ()))
        try:
            os.makedirs(cache_dir(), exist_ok=True)
            tmp = path + f".{os.getpid()}"
            with gzip.open(tmp, "wt", encoding="utf-8") as f:
                json.dump(known, f, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            pass
    return {w: set(known[w]) for w in words if known.get(w)}


class Sources:
    def __init__(self, prefixes, root=ROOT):
        # Hunspell be .aff failo neveikia, todėl šaltinį imame tik turint abu failus, kaip has_dic tikrinimas.py.
        self.prefixes = {k: v for k, v in prefixes.items() if v and os.path.exists(v + ".dic") and os.path.exists(v + ".aff")}
        self.flags = {k: source_flags(v) for k, v in self.prefixes.items()}
        entries = our_entries(root)
        heads = sorted({e.partition("/")[0] for e in entries})
        by_head = collections.defaultdict(list)
        for e in entries:
            by_head[e.partition("/")[0]].append(e)
        # Mūsų įrašus grupuojame pagal šaltinio lemą, nes vienai lemai gali priklausyti keli įrašai (veiksmažodžio šeima, įvardžio formos).
        self.groups = {}
        for k, p in self.prefixes.items():
            g = collections.defaultdict(set)
            for h, ls in cached_stems(p, heads).items():
                # Antraštė, kuri pati yra šaltinio lema, priklauso tik sau, nes jos sutapimas su kitos lemos forma (žiopla ir žioplas) yra homografas.
                if h in self.flags[k]:
                    continue
                for lemma in ls:
                    # Veiksmažodžio įrašas (judėjo/P) priklauso tik veiksmažodžio lemai, ne daiktavardžiui, su kurio forma sutampa.
                    es = [e for e in by_head[h] if lemma.endswith(("ti", "tis")) or not set(e.partition("/")[2]) & set("TEPY")]
                    g[lemma].update(es)
            for h in heads:
                if h in self.flags[k]:
                    g[h].update(by_head[h])
            self.groups[k] = g
        self.by_flag = {}
        for k, fl in self.flags.items():
            idx = collections.defaultdict(list)
            for w, fs in fl.items():
                if w in self.groups[k]:
                    idx[frozenset(fs)].append(w)
            self.by_flag[k] = idx
        self.lemmas = sorted({w for g in self.groups.values() for w in g})
        self.heads = set(heads)
        self.entries = set(entries)


def common_suffix(a, b):
    n = 0
    while n < min(len(a), len(b)) and a[-1 - n] == b[-1 - n]:
        n += 1
    return n


def key(c):
    # Žymių tvarka Hunspell neturi reikšmės, todėl variantus lyginame kaip žymių aibes.
    return frozenset((e.partition("/")[0], frozenset(e.partition("/")[2])) for e in c)


def transfer(analog, entries, lemma):
    # Analogo šaknį keičiame kandidato šaknimi, o galūnes ir žymes paliekame, todėl perkeliama visa įrašų šeima.
    n = common_suffix(analog, lemma)
    a_root, c_root = analog[: len(analog) - n], lemma[: len(lemma) - n]
    out = []
    for e in sorted(entries):
        h, _, fl = e.partition("/")
        # Mažąja raide rašomai lemai tikrinio vardo įrašas netinka, nes jis kuria tik didžiąja raide rašomas formas.
        if not h.startswith(a_root) or (h[:1].isupper() and not lemma[:1].isupper()):
            return None
        out.append(c_root + h[len(a_root):] + ("/" + fl if fl else ""))
    return tuple(sorted(out))


def add(found, c, why):
    k = key(c)
    if k not in found:
        found[k] = (c, [])
    found[k][1].append(why)


def candidates(src, lemma, exclude_self=False):
    found = collections.OrderedDict()
    for k in src.flags:
        fs = src.flags[k].get(lemma)
        pool = []
        if fs:
            for w in src.by_flag[k].get(frozenset(fs), []):
                if not (exclude_self and w == lemma):
                    pool.append(w)
        pool.sort(key=lambda w: (-common_suffix(w, lemma), w))
        for w in pool[:ANALOGS]:
            c = transfer(w, src.groups[k][w], lemma)
            if c:
                add(found, c, f"{k}:{w}")
    for c, why in [v for v in list(found.values())]:
        v = toggle_n(c)
        if v:
            for x in why:
                add(found, v, x + "±N")
    if not found:
        # Be šaltinio žymės imame mūsų lemas su ilgiausia bendra galūne, nes galūnė dažniausiai lemia kaitybą.
        pool = [w for w in src.lemmas if not (exclude_self and w == lemma) and common_suffix(w, lemma) >= MIN_SUFFIX]
        pool.sort(key=lambda w: (-common_suffix(w, lemma), w))
        for w in pool[: ANALOGS * 3]:
            for g in src.groups.values():
                if w in g:
                    c = transfer(w, g[w], lemma)
                    if c:
                        add(found, c, f"galūnė:{w}")
                    break
    return {c: why for c, why in found.values()}


def toggle_n(c):
    # Priešdėlis ne- priklauso nuo žodžio vartosenos, ne nuo kaitybos, todėl abu variantus vertina tekstynai.
    out = []
    # Veiksmažodžio ne- formos taisyklingos visada, o retų veiksmažodžių tekstynai jų tiesiog neturi, todėl jų nekeičiame.
    if any(set(e.partition("/")[2]) & set("TEP") for e in c):
        return None
    for e in c:
        h, _, fl = e.partition("/")
        if not fl or not set(fl) & set("BDQU"):
            out.append(e)
        elif "N" in fl:
            rest = fl.replace("N", "")
            out.append(h + ("/" + rest if rest else ""))
        else:
            out.append(h + "/" + fl + "N")
    out = tuple(sorted(out))
    return out if out != c else None


def expand(cands, aff):
    # Visus kandidatus išskleidžiame vienu unmunch kvietimu su žymekliu, kad nereikėtų tūkstančių procesų.
    res = {}
    with tempfile.TemporaryDirectory() as tmp:
        for c in cands:
            p = os.path.join(tmp, "e.dic")
            with open(p, "w", encoding="utf-8") as f:
                f.write(f"{len(c)}\n" + "\n".join(c) + "\n")
            out = subprocess.run(["unmunch", p, aff], capture_output=True, check=False).stdout.decode("utf-8", "replace")
            res[c] = {w for w in out.split() if w}
    return res


def load_corpora(paths, wanted):
    # Taisyklė: balai remiasi visais tekstynais (BLKT, knygos, DLKT, MATAS, LKI, KLASIUS, DLKŽ formos), todėl run.sh perduoda kiekvieną lentelę.
    per = []
    for p in paths:
        per.extend(load_one(p, wanted))
    seen = {}
    for c in per:
        for w, n in c.items():
            t, s = seen.get(w, (0, 0))
            seen[w] = (t + n, s + 1)
    return seen


def found(seen, w):
    t, s = seen.get(w.lower(), (0, 0))
    return s >= MIN_SOURCES or t >= MIN_SEEN


def load_one(p, wanted):
    return list(load_named(p, wanted).values())


def load_named(p, wanted):
    if not p or not os.path.exists(p):
        return {}
    # Tą pačią lentelę parquet formatu pyarrow perskaito daug greičiau nei TSV eilutėmis.
    if p.endswith(".tsv.gz") and os.path.exists(p[: -len(".tsv.gz")] + ".parquet"):
        p = p[: -len(".tsv.gz")] + ".parquet"
    if p.endswith(".parquet"):
        import pyarrow as pa
        import pyarrow.compute as pc
        import pyarrow.parquet as pq
        names = pq.ParquetFile(p).schema_arrow.names
        # Kitų tekstynų lentelė jungia kelis tekstynus, todėl kiekvienas skaičiuojamas kaip atskiras šaltinis.
        n = "kiekis" if "kiekis" in names else "jcl_kiekis"
        cols = ["forma_maz", n] + [x for x in ("tekstynas", "dlkz") if x in names]
        vs = pa.array(sorted(wanted), pa.string())
        by = collections.defaultdict(collections.Counter)
        # Lentelė gali turėti milijonus eilučių, todėl ją skaitome dalimis, kad CI užtektų atminties.
        for b in pq.ParquetFile(p).iter_batches(columns=cols, batch_size=1000000):
            m = pc.is_in(b["forma_maz"], value_set=vs)
            # DLKŽ6 vietovardžių (dlkz 2) mažosiomis raidėmis rašomos formos sutampa su bendriniais žodžiais, todėl jų neimame.
            if "dlkz" in cols:
                m = pc.and_(m, pc.equal(b["dlkz"], 1))
            b = b.filter(m)
            corp = b["tekstynas"].to_pylist() if "tekstynas" in cols else [p] * b.num_rows
            for w, k, c in zip(b["forma_maz"].to_pylist(), b[n].to_pylist(), corp, strict=True):
                by[os.path.basename(c)][w] += int(k or 0)
        return dict(by)
    seen = collections.Counter()
    op = gzip.open if p.endswith(".gz") else open
    with op(p, "rt", encoding="utf-8", errors="replace") as f:
        dz = None
        for i, line in enumerate(f):
            cells = line.rstrip("\n").split("\t")
            if i == 0 and "dlkz" in cells:
                dz = cells.index("dlkz")
                continue
            if dz is not None and (len(cells) <= dz or cells[dz] != "1"):
                continue
            w = cells[0].lower()
            n = cells[1] if len(cells) > 1 else ""
            if w in wanted and n.isdigit():
                seen[w] += int(n)
    return {os.path.basename(p): seen}


def load_lemmas(paths, wanted):
    # Lemų šaltiniai (DLKŽ6, MATAS, SIMAS) rodo, kokia antraštė yra žodyno lema, todėl skaitome tik stulpelį lema.
    out = set()
    for p in paths:
        if p and p.endswith(".tsv.gz") and os.path.exists(p[: -len(".tsv.gz")] + ".parquet"):
            p = p[: -len(".tsv.gz")] + ".parquet"
        if not p or not os.path.exists(p):
            continue
        if p.endswith(".parquet"):
            import pyarrow as pa
            import pyarrow.compute as pc
            import pyarrow.parquet as pq
            t = pq.read_table(p, columns=["lema"])
            t = t.filter(pc.is_in(t["lema"], value_set=pa.array(sorted(wanted), pa.string())))
            out.update(t["lema"].to_pylist())
            continue
        op = gzip.open if p.endswith(".gz") else open
        with op(p, "rt", encoding="utf-8", errors="replace") as f:
            head = next(f, "").rstrip("\n").split("\t")
            col = head.index("lema") if "lema" in head else 0
            for line in f:
                cells = line.rstrip("\n").split("\t")
                if len(cells) > col and cells[col] in wanted:
                    out.add(cells[col])
    return out


class Annotation:
    # MATAS ir SIMAS anotacija formą sieja su lema ir MULTEXT žyma, todėl ji atskiria homografus ir rodo vartojamas kategorijas.
    def __init__(self, paths):
        self.paths = []
        for p in paths:
            if p and p.endswith(".parquet") and os.path.exists(p):
                import pyarrow.parquet as pq
                if "multext" in pq.ParquetFile(p).schema_arrow.names:
                    self.paths.append(p)
        self.form_lemmas = {}
        self.lemmas = set()
        self.degree = set()

    def rows(self, col, wanted):
        # Lentelės turi šimtus tūkstančių eilučių, todėl pyarrow iš karto atrenka tik reikalingas formas ar lemas.
        import pyarrow as pa
        import pyarrow.compute as pc
        import pyarrow.parquet as pq
        for p in self.paths:
            t = pq.read_table(p, columns=["forma", "lema", "multext"])
            t = t.filter(pc.is_in(pc.utf8_lower(t[col]), value_set=pa.array(sorted(wanted), pa.string())))
            yield from zip(t["forma"].to_pylist(), t["lema"].to_pylist(), t["multext"].to_pylist(), strict=True)

    def load_lemmas(self, wanted):
        for _f, lem, m in self.rows("lema", wanted):
            if lem and not lem.startswith("("):
                self.lemmas.add(lem.lower())
                # Aukštesniojo ir aukščiausiojo laipsnio būdvardžio formos (Agc, Ags) rodo kokybinį būdvardį.
                if m and m.startswith("A") and len(m) > 2 and m[2] in "cs":
                    self.degree.add(lem.lower())

    def load_forms(self, wanted):
        out = collections.defaultdict(set)
        for f, lem, _m in self.rows("forma", wanted):
            if f and lem and not lem.startswith("("):
                out[f.lower()].add(lem.lower())
        self.form_lemmas = out


def has_head(c, lemma):
    return any(e.partition("/")[0] == lemma for e in c)


def accepted(prefix, words):
    out = run(["hunspell", "-i", "UTF-8", "-d", prefix, "-l"], "\n".join(words) + "\n")
    # Kai Hunspell nepavyko, nė viena forma nelaikoma priimta, kad nebūtų siūlomos visos žymos.
    return set() if out is None else set(words) - set(out.split())


def lemmas_of(src, heads):
    # Visas antraštes siunčiame vienu Hunspell kvietimu kiekvienam šaltiniui, nes didelis PR turi tūkstančius įrašų.
    out, rest = {}, sorted(set(heads))
    for k in ("dml", "sem"):
        if k in src.prefixes and rest:
            st = stems(src.prefixes[k], rest) or {}
            for h in rest:
                s = st.get(h)
                if s:
                    # Kai šaltinis žodį turi kaip lemą, imame jį, nes trumpesnis stemas gali būti kita lema.
                    out[h] = h if h in s else min(s, key=lambda x: (x[:1].isupper(), len(x)))
            rest = [h for h in rest if h not in out]
    out.update({h: h for h in rest})
    return out


def lemma_of(src, head):
    return lemmas_of(src, [head])[head]


# Veiksmažodžių priešdėlių žymės ir jų pridedamas priešdėlis; a ir b prieš lūpinį ar dantinį gauna jungiamąjį i.
VERB_PFX = dict(zip("abcdefghijklmnopqrstuvwx", ["ap", "at", "į", "iš", "nu", "pa", "par", "per", "pra", "pri", "su", "už",
                                                  "apsi", "atsi", "įsi", "išsi", "nusi", "pasi", "parsi", "persi", "prasi", "prisi", "susi", "užsi"], strict=True))


# Šaltiniai ir anotacija ne-, sangrąžinius ir priešdėlinius žodžius laiko atskiromis lemomis, o mūsų žymės juos kuria iš tos pačios antraštės.
LEMMA_PFX = {"", "ne", "nebe", "be", "te", "tebe"} | set(VERB_PFX.values()) | {"ne" + p for p in VERB_PFX.values()}


def own_lemma(stems_, heads, pfx=LEMMA_PFX, separate=frozenset()):
    for s in stems_:
        s = s.lower()
        for h in heads:
            for base in (h, h + "s"):
                p = s[: len(s) - len(base)]
                # Savarankiškas ne- žodis (nekaltybė prie kaltybė) yra kita lema, todėl jo formos šiai lemai nepriklauso.
                if s.endswith(base) and p in pfx and not (p and s in separate):
                    return True
    return False


def verb_probes(h):
    # Kiekvienai žymei tikriname vieną būdingą bendraties formą, nes jos priėmimas šaltinyje rodo, ar žyma tinka.
    p = {f: x + h for f, x in VERB_PFX.items()}
    if h[:1] in "pb":
        p["a"] = "api" + h
    if h[:1] in "dt":
        p["b"] = "ati" + h
    p["R"] = h + "s"
    p["S"] = "nesi" + h
    return p


def verb_inf(c):
    infs = [e.partition("/")[0] for e in c if "T" in e.partition("/")[2] and e.partition("/")[0].endswith("ti")]
    return infs[0] if len(infs) == 1 else None


def adj_probe(h):
    # Aukštesniojo laipsnio forma (gražesnis, geresnis, žalesnis) rodo, ar būdvardis kokybinis.
    for end, cut in (("ias", 3), ("as", 2), ("us", 2)):
        if h.endswith(end):
            return h[:-cut] + "esnis"
    return None


def adjust_adj(c, ok, ann):
    # Žyma Q (laipsniai, -ai, -umas) priklauso nuo reikšmės, todėl ją sprendžia Semantika ir anotacijos laipsnių formos, o ne analogas.
    heads = [e.partition("/")[0] for e in c if "B" in e.partition("/")[2]]
    if len(heads) != 1 or heads[0] not in ok or not adj_probe(heads[0]):
        return None
    h = heads[0]
    # Q tik pridedame: jei Semantika laipsnio formos neturi, tai dar nereiškia, kad būdvardis nekokybinis.
    if any("Q" in e.partition("/")[2] for e in c) or not (adj_probe(h) in ok or h in ann.degree):
        return None
    q = True
    out = []
    for e in c:
        hh, _, fl = e.partition("/")
        if hh == h and "B" in fl:
            fl = fl.replace("Q", "") + ("Q" if q else "")
            e = hh + "/" + fl
        out.append(e)
    out = tuple(sorted(out))
    return out if key(out) != key(c) else None


def adjust_verb(c, ok):
    # Analogas gali neturėti sangrąžos ar priešdėlių, todėl šias žymes sprendžia šaltinių priimamos formos, o ne analogas.
    h = verb_inf(c)
    if not h or h not in ok:
        return None
    pr = verb_probes(h)
    refl = pr["R"] in ok
    neg_s = refl and pr["S"] in ok
    pref = {f for f in VERB_PFX if pr[f] in ok}
    out = []
    for e in c:
        hh, _, fl = e.partition("/")
        if not set(fl) & set("TEPY"):
            out.append(e)
            continue
        neg = bool(set(fl) & set("NS"))
        keep = [x for x in fl if x not in "RSON" and x not in VERB_PFX]
        up = [x for x in keep if x.isupper()]
        if refl:
            # Būtojo laiko įrašai (P, Y) sangrąžą žymi O, kiti R.
            up.append("O" if set(fl) & set("PY") else "R")
        if neg:
            up.append("S" if neg_s else "N")
        low = sorted({x for x in keep if x.islower()} | pref)
        out.append(hh + "/" + "".join(up + low))
    out = tuple(sorted(out))
    return out if key(out) != key(c) else None


def score_all(src, lemmas, aff, corpora, exclude_self=False, extra=None, lemma_files=()):
    cands = {lem: candidates(src, lem, exclude_self) for lem in lemmas}
    known = load_lemmas(lemma_files, set(lemmas))
    # Kai lemų šaltinis lemą turi, variantas be tokios antraštės (pvz., žudynė vietoj žudynės) yra kita lema, todėl jo nesiūlome.
    for lem in known:
        cs = cands.get(lem) or {}
        keep = {c: why for c, why in cs.items() if has_head(c, lem) or why == ["PR"]}
        if keep:
            cands[lem] = keep
    # Tikrinamas įrašas dalyvauja kaip vienas variantas, kad jo taškai būtų lyginami su siūlomais.
    for lem, c in (extra or {}).items():
        cs = cands.setdefault(lem, {})
        k = key(c)
        own = next((x for x in cs if key(x) == k), None)
        if own is None:
            cs[c] = ["PR"]
        else:
            cs[own] = cs[own] + ["PR"]
    ann = Annotation(lemma_files)
    probes = {w for cs in cands.values() for c in cs if verb_inf(c) for w in [verb_inf(c), *verb_probes(verb_inf(c)).values()]}
    for cs in cands.values():
        for c in cs:
            for e in c:
                h, _, fl = e.partition("/")
                if "B" in fl and adj_probe(h):
                    probes |= {h, adj_probe(h)}
    ok = set()
    for k in ("dml", "sem"):
        if k in src.prefixes and probes:
            ok |= accepted(src.prefixes[k], sorted(probes))
    ann.load_lemmas(probes | set(lemmas) | {e.partition("/")[0].lower() for cs in cands.values() for c in cs for e in c})
    # Anotacijoje sangrąžinis ir priešdėlinis veiksmažodis yra atskira lema (adaptuotis, pasiadaptuoti), todėl ji irgi patvirtina žymę.
    ok |= {w for w in probes if w in ann.lemmas}
    for cs in cands.values():
        for c, why in list(cs.items()):
            v = (adjust_verb(c, ok) or adjust_adj(c, ok, ann)) if why != ["PR"] else None
            if v:
                rest = [x for x in why if x != "PR"]
                # Tikrinamas įrašas lieka savo pavidalu, nes kitaip jo nebūtų su kuo lyginti; pataisytas variantas gauna analogų balsus.
                if "PR" in why:
                    cs[c] = ["PR"]
                else:
                    del cs[c]
                own = next((x for x in cs if key(x) == key(v)), None)
                if own is None:
                    cs[v] = [x + "±šaltinis" for x in rest]
                else:
                    cs[own] = cs[own] + rest
    allc = {c for cs in cands.values() for c in cs}
    forms = expand(allc, aff)
    words = set().union(*forms.values()) if forms else set()
    seen = load_corpora(corpora, words)
    ann.load_forms({w.lower() for w in words})
    # Šaltinių lemos kiekvienai formai leidžia atskirti, ar tekstyne rasta forma priklauso šiai lemai, ar jos homografui.
    sst = collections.defaultdict(set)
    dml = set()
    for k in ("dml", "sem"):
        if k in src.prefixes and words:
            got = stems(src.prefixes[k], sorted(words)) or {}
            if k == "dml":
                dml = set(got)
            for w, ls in got.items():
                sst[w] |= set(ls)
    out = {}
    dml_lemmas = src.flags.get("dml", {})

    # Ne- žodis, kurį žodynas jau turi kaip atskirą įrašą (nekaltybė), nėra mūsų N žymės forma; DLKŽ ne- būdvardžiai tokiais nelaikomi.
    ne_words = {p + e.partition("/")[0].lower() for cs in cands.values() for c in cs for e in c for p in ("ne", "nebe")}
    separate = frozenset(ne_words & {h.lower() for h in src.heads})

    def weight(w, lem, heads, in_dml):
        al = ann.form_lemmas.get(w.lower())
        if al and own_lemma(al, heads, separate=separate):
            return 1
        if not found(seen, w):
            return 0
        other_ann = al is not None and lem in ann.lemmas
        other_src = bool(sst.get(w)) and not own_lemma(sst[w], heads, separate=separate)
        if other_ann or other_src or (in_dml and w not in dml):
            return NONNORM_WEIGHT
        return 1

    for lem, cs in cands.items():
        rows = []
        in_dml = lem in dml_lemmas
        for c, why in cs.items():
            fs = forms[c]
            heads = {lem} | {e.partition("/")[0].lower() for e in c}
            ws = {w: weight(w, lem, heads, in_dml) for w in fs}
            att = sum(ws.values())
            # Būdvardžiui ir veiksmažodžiui šaltinių priešdėlinės formos yra įrodymas; daiktavardžiui jos tik neutralios, nes ne- daiktavardžiai reti.
            adj = not all(set(e.partition("/")[2]) <= set("DN") for e in c)
            src_ok = sum(1 for w in fs if not ws[w] and own_lemma(sst.get(w, ()), heads, separate=separate))
            norm = src_ok if adj else sum(1 for w in fs if not ws[w] and own_lemma(sst.get(w, ()), heads, pfx={""}))
            empty = len(fs) - att - src_ok
            toggled = all(x.endswith("±N") for x in why)
            cost = ADJ_TOGGLE_COST if adj else TOGGLE_COST
            rows.append((round(att, 2) + DML_WEIGHT * norm - EMPTY_COST * empty + VOTE * len(why) - cost * toggled, att, norm, empty, c, why,
                         frozenset(w for w in fs if ws[w])))
        rows.sort(key=lambda r: (-r[0], r[3], r[4]))
        out[lem] = rows
    return out


# Prieš p, b ir d, t priešdėlis ap-, at- gauna jungiamąjį i, bet žymė lieka ta pati.
PFX_FORMS = sorted([(x, f) for f, x in VERB_PFX.items()] + [("api", "a"), ("ati", "b")], key=lambda x: -len(x[0]))


def verb_family(src, base):
    for g in src.groups.values():
        es = [e for e in g.get(base, ()) if set(e.partition("/")[2]) & set("TEPY")]
        if es:
            return sorted(es)
    return sorted(e for e in src.entries if e.partition("/")[0] == base and "T" in e.partition("/")[2])


def base_verb(src, lemma):
    # Priešdėlinis ar sangrąžinis veiksmažodis, kurio pagrindas jau yra žodyne, gaunamas žyme, o ne nauju įrašu.
    if not lemma.endswith(("ti", "tis")):
        return []
    tries = [(lemma[:-1], None)] if lemma.endswith("tis") else []
    for x, f in PFX_FORMS:
        if lemma.startswith(x) and len(lemma) > len(x) + 3:
            tries.append((lemma[len(x):], f))
    for base, f in tries:
        fam = verb_family(src, base)
        if not fam:
            continue
        out = []
        for e in fam:
            h, _, fl = e.partition("/")
            add_ = f or ("O" if set(fl) & set("PY") else "R")
            if add_ not in fl:
                out.append((e, h + "/" + fl + add_))
        if out:
            return out
    return []


def removes_flags(best, mine):
    # Siūlymas tik nuima žymes, kai jo antraštės tos pačios, o žymės yra esamų poaibis.
    own = {e.partition("/")[0]: set(e.partition("/")[2]) for e in mine}
    if key(best) == key(mine) or {e.partition("/")[0] for e in best} != set(own):
        return False
    return all(set(e.partition("/")[2]) <= own[e.partition("/")[0]] for e in best)


def form_diff(src, a_entries, b_entries, aff, corpora):
    # Dviejų variantų skirtumo formos su kiekiais kiekviename tekstyne parodo, kuo remiasi siūlymas.
    fa, fb = (expand([tuple(sorted(x))], aff)[tuple(sorted(x))] for x in (a_entries, b_entries))
    diff = sorted((fa - fb) | (fb - fa))
    words = {w.lower() for w in diff}
    named = {}
    for p in corpora:
        named.update(load_named(p, words) or {os.path.basename(p): collections.Counter()})
    ok = {k: accepted(src.prefixes[k], diff) if k in src.prefixes and diff else set() for k in ("dml", "sem")}
    names = sorted(named)
    print("forma\tvariantas\t" + "\t".join(names) + "\tdlkz6\tsemantika")
    # Formos, kurių neturi nei tekstynai, nei žodynai, nieko neįrodo, todėl jas tik suskaičiuojame.
    empty = collections.Counter()
    for w in diff:
        side = "A" if w in fa else "B"
        cells = [named[n].get(w.lower(), 0) for n in names]
        flags = (int(w in ok["dml"]), int(w in ok["sem"]))
        if not any(cells) and not any(flags):
            empty[side] += 1
            continue
        print(f"{w}\t{side}\t" + "\t".join(map(str, cells)) + f"\t{flags[0]}\t{flags[1]}")
    print(f"# tik A: {len(fa - fb)} formų, tik B: {len(fb - fa)} formų; niekur nerastų: A {empty['A']}, B {empty['B']}", file=sys.stderr)
    return 0


def main():
    p = argparse.ArgumentParser(description="Siūlo ispell-lt įrašus ir žymes naujoms lemoms pagal DLKŽ6 ir Semantikos analogus bei tekstynų formas.")
    p.add_argument("lemos", nargs="?", help="failas su lemomis po vieną eilutėje (pirmas stulpelis) arba - (stdin)")
    p.add_argument("--aff", default=os.path.join(ROOT, "build", "myspell", "lt_LT.aff"), help="mūsų myspell .aff (make myspell)")
    p.add_argument("--dml6", help="DLKŽ6 Hunspell žodyno kelias be plėtinio")
    p.add_argument("--semantika", help="Semantikos Hunspell žodyno kelias be plėtinio")
    p.add_argument("--tekstynas", action="append", default=[], help="formų lentelė: forma TAB kiekis (.tsv, .gz) arba parquet su forma_maz ir kiekis; galima kartoti")
    p.add_argument("--lemos-saltinis", dest="lemu_failai", action="append", default=[], help="lemų sąrašas: TSV su stulpeliu lema (.tsv, .gz) arba parquet su stulpeliu lema; galima kartoti")
    p.add_argument("--tikslumas", type=int, default=0, help="patikrinti N mūsų lemų, tarsi jų nebūtų žodyne")
    p.add_argument("--alternatyvos", type=int, default=3)
    p.add_argument("--be-tekstynu", action="store_true", help="vertinti tik pagal analogus, be tekstynų formų")
    p.add_argument("--skirtumas", nargs=2, metavar=("A", "B"), help="dviejų įrašų rinkinių (tarpais atskirtų) skirtumo formos su kiekiais tekstynuose")
    a = p.parse_args()
    if not a.lemos and not a.skirtumas and not a.tikslumas:
        p.error("nurodykite lemų failą, --skirtumas arba --tikslumas")
    # Be tekstynų balai remiasi vien analogais, todėl tokį paleidimą leidžiame tik aiškiai paprašius.
    if not a.tekstynas and not a.be_tekstynu:
        p.error("nenurodytas nė vienas --tekstynas; be tekstynų siūlymai remiasi tik analogais (jei to ir reikia, pridėkite --be-tekstynu)")
    src = Sources({"dml": a.dml6, "sem": a.semantika})
    if a.skirtumas:
        return form_diff(src, a.skirtumas[0].split(), a.skirtumas[1].split(), a.aff, a.tekstynas)
    if a.tikslumas:
        return accuracy(src, a)
    if a.lemos == "-":
        text = sys.stdin.read()
    else:
        with open(a.lemos, encoding="utf-8") as f:
            text = f.read()
    lemmas = [line.split("\t")[0].strip() for line in text.splitlines() if line.strip() and not line.startswith("lema\t")]
    res = score_all(src, lemmas, a.aff, a.tekstynas, lemma_files=a.lemu_failai)
    print("lema\tsiulymas\ttaskai\trasta\tdlkz6\ttuscios\tanalogai\talternatyvos\tskirtumas\tbazinis")
    for lem in lemmas:
        rows = res.get(lem) or []
        base = "; ".join(f"{o} → {n}" for o, n in base_verb(src, lem))
        if not rows:
            print(f"{lem}\t\t\t\t\t\t\t\t\t{base}")
            continue
        s, att, norm, empty, c, why, seen_ = rows[0]
        alt = " | ".join(f"{' '.join(r[4])} ({r[0]:.1f})" for r in rows[1: 1 + a.alternatyvos])
        # Rastų formų skirtumas su antru variantu rodo, ar pranašumas remiasi tekstynais, ar tik analogais.
        diff = f"+{len(seen_ - rows[1][6])} −{len(rows[1][6] - seen_)}" if len(rows) > 1 else ""
        print(f"{lem}\t{' '.join(c)}\t{s:.1f}\t{att}\t{norm}\t{empty}\t{','.join(why[:3])}\t{alt}\t{diff}\t{base}")
    return 0


def accuracy(src, a):
    import random
    g = src.groups.get("dml") or next(iter(src.groups.values()))
    pool = sorted(lem for lem, es in g.items() if es and lem.islower())
    random.Random(1).shuffle(pool)
    pool = pool[: a.tikslumas]
    res = score_all(src, pool, a.aff, a.tekstynas, exclude_self=True, lemma_files=a.lemu_failai)
    # Tikrinių vardų įrašai priklauso kitai lemai, todėl mažąja raide rašomos lemos atsakyme jų nelaikome.
    want_all = {lem: tuple(sorted(e for e in g[lem] if not e[:1].isupper())) for lem in pool}
    pool = [lem for lem in pool if want_all[lem]]
    fw = expand(set(want_all.values()) | {r[0][4] for r in res.values() if r}, a.aff)
    seen = load_corpora(a.tekstynas, set().union(*fw.values()))
    ok, by_pos, miss = 0, collections.Counter(), []
    cover, gained, lost = collections.Counter(), collections.Counter(), collections.Counter()
    for lem in pool:
        want = want_all[lem]
        got = res[lem][0][4] if res[lem] else None
        same = got is not None and key(got) == key(want)
        kind0 = "veiksm." if any(("/" in e and set(e.split("/")[1]) & set("TEP")) for e in want) else "kiti"
        tf, gf = fw[want], fw.get(got, set()) if got else set()
        cover[(kind0, len(tf & gf) >= 0.95 * len(tf))] += 1
        gained[kind0] += sum(1 for w in gf - tf if found(seen, w))
        lost[kind0] += sum(1 for w in tf - gf if found(seen, w))
        kind = "veiksm." if any(("/" in e and set(e.split("/")[1]) & set("TEP")) for e in want) else "kiti"
        by_pos[(kind, same)] += 1
        if same:
            ok += 1
        elif sum(1 for m in miss if m[0] == kind) < 25:
            miss.append(kind + " " + f"{lem}: tikra {' '.join(want)} | siūlyta {' '.join(got) if got else '-'}")
    print(f"tikslumas {ok}/{len(pool)} = {ok / max(1, len(pool)):.1%}")
    for k in sorted({k for k, _ in by_pos}):
        t, f = by_pos[(k, True)], by_pos[(k, False)]
        print(f"  {k}: {t}/{t + f} = {t / max(1, t + f):.1%}")
    for k in sorted({k for k, _ in cover}):
        t, f = cover[(k, True)], cover[(k, False)]
        print(f"  {k}: apima ≥ 95 % tikrų formų {t}/{t + f} = {t / max(1, t + f):.1%}; rastų formų siūlymas prideda {gained[k]}, praranda {lost[k]}")
    print("\n".join(sorted(miss)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
