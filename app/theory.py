"""
SoundJam - tiny music theory helpers: note names and chord recognition.

chord_name({60, 64, 67}) -> "C maj"
chord_name({64, 67, 72}) -> "C maj/E"    (first inversion: bass is not the root)
chord_name({57, 60, 64, 67}) -> "A min7"
"""
from __future__ import annotations

NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")

# interval sets (semitones above the root) -> chord quality label, most specific first
CHORD_TEMPLATES: list[tuple[frozenset[int], str]] = [
    (frozenset({0, 4, 7, 11, 14}), "maj9"),
    (frozenset({0, 3, 7, 10, 14}), "min9"),
    (frozenset({0, 4, 7, 10, 14}), "9"),
    (frozenset({0, 4, 7, 11}), "maj7"),
    (frozenset({0, 3, 7, 10}), "min7"),
    (frozenset({0, 4, 7, 10}), "7"),
    (frozenset({0, 3, 6, 9}), "dim7"),
    (frozenset({0, 3, 6, 10}), "m7b5"),
    (frozenset({0, 4, 8, 10}), "aug7"),
    (frozenset({0, 3, 7, 11}), "minMaj7"),
    (frozenset({0, 4, 7, 9}), "6"),
    (frozenset({0, 3, 7, 9}), "min6"),
    (frozenset({0, 4, 7, 14}), "add9"),
    (frozenset({0, 3, 7, 14}), "min add9"),
    (frozenset({0, 5, 7, 10}), "7sus4"),
    (frozenset({0, 4, 7}), "maj"),
    (frozenset({0, 3, 7}), "min"),
    (frozenset({0, 3, 6}), "dim"),
    (frozenset({0, 4, 8}), "aug"),
    (frozenset({0, 2, 7}), "sus2"),
    (frozenset({0, 5, 7}), "sus4"),
    (frozenset({0, 7}), "5"),
    (frozenset({0, 4}), "maj (no 5)"),
    (frozenset({0, 3}), "min (no 5)"),
]


def pitch_name(n: int) -> str:
    """60 -> C4"""
    return f"{NOTE_NAMES[n % 12]}{n // 12 - 1}"


def note_list(notes) -> str:
    return " ".join(pitch_name(n) for n in sorted(notes))


def chord_name(notes) -> str:
    """
    Name the chord formed by the held MIDI notes. Returns "" for fewer than two
    distinct pitch classes, a single note name for one note.
    Picks the interpretation whose root is lowest in the voicing when several
    templates match (so C-E-G-A is "A min7/C" only if nothing simpler fits with
    a lower root; here "C 6" wins because C is the bass).
    """
    notes = sorted(set(int(n) for n in notes))
    if not notes:
        return ""
    if len(notes) == 1:
        return pitch_name(notes[0])
    pcs = sorted({n % 12 for n in notes})
    if len(pcs) == 1:
        return NOTE_NAMES[pcs[0]] + " octave"
    bass_pc = notes[0] % 12
    best: tuple[int, int, str, int] | None = None     # (score, template size, label, root)
    for root in pcs:
        rel = frozenset((pc - root) % 12 for pc in pcs)
        for template, label in CHORD_TEMPLATES:
            # 9ths live an octave up; compare modulo 12
            tmpl = frozenset(i % 12 for i in template)
            if rel == tmpl:
                score = 2 if root == bass_pc else 1            # prefer the bass as root
                size = len(template)
                cand = (score, size, label, root)
                if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                    best = cand
    if best is None:
        # no exact template: fall back to "root + intervals" with the bass as root
        return f"{NOTE_NAMES[bass_pc]} ?"
    _score, _size, label, root = best
    name = f"{NOTE_NAMES[root]} {label}"
    if root != bass_pc:
        name += f"/{NOTE_NAMES[bass_pc]}"
    return name
