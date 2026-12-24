##
##  Makefile for Lithuanian ispell dictionary
##

# Viską surenka tools/surinkti.py, todėl be make jį galima paleisti ir tiesiogiai (MS Windows: py tools/surinkti.py dists).

VERSION := 1.3.2

DICTS := lietuviu.zodziai \
         lietuviu.jargon \
         lietuviu.vardai \
         lietuviu.veiksmazodziai \
         lietuviu.ivpk \
         lietuviu.ivairus

PYTHON ?= python3

TARGETS := all lietuviu.dict myspell lietuviu.hash install aspell sort clean \
           dists dist-src dist-myspell dist-hyph dist-xpi dist-oxt dist-aspell

# Lygiagretūs procesai rašytų tuos pačius failus, todėl tikslai vykdomi po vieną.
.NOTPARALLEL:

.PHONY: $(TARGETS)
$(TARGETS):
	$(PYTHON) tools/surinkti.py VERSION=$(VERSION) $@
