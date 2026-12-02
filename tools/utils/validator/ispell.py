#!/usr/bin/env python3
"""
Priemonės kreiptis į ispell žodyną.

$Id: ispell.py,v 1.1 2003/06/11 10:06:48 alga Exp $
"""
import os
import subprocess

def splitEntry(line):
    line = line.strip()
    index = line.find("#")
    if index >= 0:
        line = line[:index]
        line = line.strip()
    index = line.find("/")
    if index >= 0:
        word = line[:index]
        flags = line[index+1:]
        return word, flags
    return line, ""

def expand(line):
    """Grąžina surūšiuotą sąrašą žodžių, į kuriuos išsiskleidžia eilutė"""

    # žodyną perduodame per -d: ispell 3.4 lūžta, kai DICTIONARY yra ilgas kelias
    cmd = ["ispell", "-e"]
    env = dict(os.environ)
    dictionary = env.pop("DICTIONARY", None)
    if dictionary:
        cmd += ["-d", dictionary]
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8"
    )
    stdout, _ = proc.communicate(input=line)
    if proc.returncode != 0:
        raise RuntimeError("ispell -e baigėsi su kodu %d" % proc.returncode)
    words = stdout.split()
    words.sort()
    return words
