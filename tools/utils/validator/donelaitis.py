#!/usr/bin/env python3
"""
Priemonės žodžių ieškoti VDU KLC tekstyne per webinį interfeisą.

$Id: donelaitis.py,v 1.1 2003/06/11 10:06:48 alga Exp $
"""
import urllib.parse
import urllib.request
import re
import ispell
import sys

# DLKT dalys: grožinė, negrožinė, administracinė, publicistika, sakytinė
CORPORA = ("Gro", "Neg", "Adm", "Pub", "Sak")

def parseTable(html):
    tag = re.compile('<.*?>')
    td  = re.compile('<td .*?>')
    tr  = re.compile('<tr .*?>')

    html = td.sub('<td>', html)
    html = tr.sub('<tr>', html)

    # rezultatų lentelė yra vidinė (paskutinė) puslapio lentelė
    start = html.rfind('<table')
    table = html[start:html.find('</table', start)]
    row_index = table.find('<tr')
    rows = table.split('<tr>')[1:]
    table = ()
    for row in rows:
        cols = row.split('<td>')[1:]
        result = ()
        for col in  cols:
            col = tag.sub('', col)
            col = col.strip()
            result += (col,)
        if result:
            table += (result,)
    return table

class CorpusWord:

    def __init__(self, word, prefetch=True):
        self.word = word
        self.url = "https://tekstynas.vdu.lt/tekstynas/simple.search"
        self.html = None
        if prefetch:
            self.fetch()

    def fetch(self):
        """Atsisiunčia ir išlukštena tekstyno duomenis"""
        if self.html is None:
            query = urllib.parse.urlencode(
                [("word", self.word), ("hitsPerPage", "100")] +
                [("corpus", c) for c in CORPORA]).encode("ascii")
            self.html = urllib.request.urlopen(
                self.url, query, timeout=60).read().decode("utf-8")
        self.data = parseTable(self.html)

    def totalMatches(self):
        """Grąžina kiek viso žodžio pasirodymų yra tekstyne"""
        # stulpelis 3 yra pavartojimų skaičius; suvestinės eilutė neturi dalies pavadinimo
        result = 0
        for row in self.data:
            if len(row) != 5 or not row[0]:
                continue
            try:
                result += int(row[3])
            except ValueError:
                pass
        return result


def sortWords(dict=None, all_forms=False):
    """Visus žodžius iš žodyno ieškom tekstyne ir spausdinam su
    pasitaikymų dažniais."""

    # XXX: Unit tests!

    if dict is None:
        dict = open(sys.argv[1], encoding="utf-8")

    results = []
    for line in dict.readlines():

        line = line.strip()
        word = ispell.splitEntry(line)[0]

        if all_forms:
            words = ispell.expand(line)
        else:
            words = [word]

        for word in words:
            if word:
                print(word, end=' ')
                w = CorpusWord(word)
                c = w.totalMatches()
                results.append((c, word))

    results.sort()
    return ["%d\t%s" % (c, w) for c, w in results]

if __name__ == '__main__':
    # Windows'e nukreipta išvestis kitaip būtų cp1252, kuri neturi lietuviškų raidžių
    sys.stdout.reconfigure(encoding="utf-8")
    print("\n".join(sortWords()))
