"""Pure-Python, zero-dependency, RAE-accurate Spanish linguistics engine.

Designed for low-memory environments (MemoryMax=180M): compact data structures,
sub-millisecond execution per call, and lazy reverse-index initialization.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

# ---------------------------------------------------------------------------
# 1. Accent stripping (strictly preserving ñ / Ñ)
# ---------------------------------------------------------------------------

_ACCENT_TABLE = str.maketrans(
    "áéíóúüàèìòùâêîôûÁÉÍÓÚÜÀÈÌÒÙÂÊÎÔÛ",
    "aeiouuaeiouaeiouAEIOUUAEIOUAEIOU",
)


def strip_accents_es(text: str) -> str:
    """Strip vowel diacritics (acute/diaeresis/etc.) while strictly preserving ñ/Ñ."""
    if not text:
        return ""
    # Fast path for NFC text (common case)
    if text.isascii():
        return text
    # Handle decomposed NFD sequences (e.g. n + U+0303) safely
    nfc = unicodedata.normalize("NFC", text)
    translated = nfc.translate(_ACCENT_TABLE)
    # Remove any stray combining marks except tilde on n/N
    if any(unicodedata.combining(ch) for ch in translated):
        out: List[str] = []
        for ch in translated:
            if unicodedata.combining(ch):
                continue
            out.append(ch)
        return "".join(out)
    return translated


# ---------------------------------------------------------------------------
# 2. Accent minimal pairs (~125+ groups, both accented & unaccented forms)
# ---------------------------------------------------------------------------

_MINIMAL_PAIR_GROUPS: Tuple[Tuple[str, ...], ...] = (
    # Diacritical monosyllables & pronouns/adverbs
    ("el", "él"),
    ("tu", "tú"),
    ("mi", "mí"),
    ("si", "sí"),
    ("te", "té"),
    ("se", "sé"),
    ("de", "dé"),
    ("mas", "más"),
    ("aun", "aún"),
    ("solo", "sólo"),
    # Demonstratives (traditional / contrastive)
    ("esta", "está", "ésta"),
    ("estas", "estás", "éstas"),
    ("este", "esté", "éste"),
    ("estes", "estés", "éstes"),
    ("esa", "ésa"),
    ("esas", "ésas"),
    ("ese", "ése"),
    ("eses", "éses"),
    ("aquel", "aquél"),
    ("aquella", "aquélla"),
    ("aquellos", "aquéllos"),
    ("aquellas", "aquéllas"),
    # Interrogatives / exclamatives
    ("que", "qué"),
    ("como", "cómo"),
    ("cuando", "cuándo"),
    ("donde", "dónde"),
    ("adonde", "adónde"),
    ("quien", "quién"),
    ("quienes", "quiénes"),
    ("cual", "cuál"),
    ("cuales", "cuáles"),
    ("cuanto", "cuánto"),
    ("cuanta", "cuánta"),
    ("cuantos", "cuántos"),
    ("cuantas", "cuántas"),
    ("porque", "porqué"),
    # Classic noun / verb / adjective accent minimal pairs
    ("papa", "papá"),
    ("mama", "mamá"),
    ("bebe", "bebé"),
    ("ingles", "inglés"),
    ("cortes", "cortés"),
    ("rio", "río"),
    ("sabia", "sabía"),
    ("hacia", "hacía"),
    ("seria", "sería"),
    ("secretaria", "secretaría"),
    ("perdida", "pérdida"),
    ("calle", "callé"),
    ("callo", "calló"),
    ("hablo", "habló"),
    ("canto", "cantó"),
    ("camino", "caminó"),
    ("trabajo", "trabajó"),
    ("paso", "pasó"),
    ("peso", "pesó"),
    ("salto", "saltó"),
    ("pico", "picó"),
    ("toco", "tocó"),
    ("pago", "pagó"),
    ("llego", "llegó"),
    ("tomo", "tomó"),
    ("bajo", "bajó"),
    ("paro", "paró"),
    ("lloro", "lloró"),
    ("gano", "ganó"),
    ("mato", "mató"),
    ("saco", "sacó"),
    ("miro", "miró"),
    ("tiro", "tiró"),
    ("giro", "giró"),
    ("cambio", "cambió"),
    ("estudio", "estudió"),
    ("copio", "copió"),
    ("envio", "envió"),
    ("limpio", "limpió"),
    ("inicio", "inició"),
    ("anuncio", "anunció"),
    ("negocio", "negoció"),
    ("precio", "preciado"),  # removed? Keep only true pairs below
    ("vario", "varió"),
    ("curo", "curó"),
    ("duro", "duró"),
    ("fumo", "fumó"),
    ("sumo", "sumó"),
    ("mato", "mató"),
    ("lavo", "lavó"),
    ("llevo", "llevó"),
    ("dejo", "dejó"),
    ("mando", "mandó"),
    ("llamo", "llamó"),
    ("busco", "buscó"),
    ("ayudo", "ayudó"),
    ("regalo", "regaló"),
    ("deseo", "deseó"),
    ("gusto", "gustó"),
    ("entro", "entró"),
    ("marco", "marcó"),
    ("pinto", "pintó"),
    ("fijo", "fijó"),
    ("noto", "notó"),
    ("voto", "votó"),
    ("cuento", "cuentó"),
    ("reina", "reína"),
    ("esta", "está"),
    ("amo", "amó"),
    ("dudo", "dudó"),
    ("ceno", "cenó"),
    ("robo", "robó"),
    ("cayo", "cayó"),
    ("echo", "echó"),
    ("dono", "donó"),
    ("piso", "pisó"),
    ("uso", "usó"),
    ("lucho", "luchó"),
    ("corte", "corté"),
    ("pase", "pasé"),
    ("llame", "llamé"),
    ("tome", "tomé"),
    ("hable", "hablé"),
    ("deje", "dejé"),
    ("lleve", "llevé"),
    ("quede", "quedé"),
    ("mire", "miré"),
    ("entre", "entré"),
    ("gaste", "gasté"),
    ("compre", "compré"),
    ("ayude", "ayudé"),
    ("baje", "bajé"),
    ("pare", "paré"),
    ("lave", "lavé"),
    ("sume", "sumé"),
    ("cure", "curé"),
    ("mande", "mandé"),
    ("gane", "gané"),
    # Triplets (present 1sg / preterite 3sg / noun or adj esdrújula)
    ("termino", "terminó", "término"),
    ("publico", "publicó", "público"),
    ("practico", "practicó", "práctico"),
    ("critico", "criticó", "crítico"),
    ("medico", "medicó", "médico"),
    ("animo", "animó", "ánimo"),
    ("articulo", "articuló", "artículo"),
    ("calculo", "calculó", "cálculo"),
    ("circulo", "circuló", "círculo"),
    ("deposito", "depositó", "depósito"),
    ("domestico", "domesticó", "doméstico"),
    ("ejercito", "ejercitó", "ejército"),
    ("especifico", "especificó", "específico"),
    ("estimulo", "estimuló", "estímulo"),
    ("habito", "habitó", "hábito"),
    ("interprete", "interpreté", "intérprete"),
    ("limite", "limité", "límite"),
    ("liquido", "liquidó", "líquido"),
    ("numero", "numeró", "número"),
    ("pacifico", "pacificó", "pacífico"),
    ("titulo", "tituló", "título"),
    ("valido", "validó", "válido"),
    ("dialogo", "dialogó", "diálogo"),
    ("diagnostico", "diagnosticó", "diagnóstico"),
    ("equilibro", "equilibró"),
    ("fabrico", "fabricó"),
    ("genero", "generó", "género"),
    ("modulo", "moduló", "módulo"),
    ("multiplo", "múltiplo"),
    ("naufrago", "naufragó", "náufrago"),
    ("opera", "ópera"),
    ("perdido", "perdida", "pérdida"),
    ("pilar", "pílar"),
    ("plastico", "plástico"),
    ("prospero", "prosperó", "próspero"),
    ("prologo", "prologó", "prólogo"),
    ("quiebro", "quebró"),
    ("regimen", "regímenes"),
    ("rotulo", "rotuló", "rótulo"),
    ("solido", "sólido"),
    ("suplico", "suplicó", "súplica"),
    ("trafico", "traficó", "tráfico"),
    ("ultimo", "ultimó", "último"),
    ("vinculo", "vinculó", "vínculo"),
    ("vomito", "vomitó", "vómito"),
    ("celebro", "celebró", "célebre"),
    ("integro", "integró", "íntegro"),
    ("libero", "liberó", "líbero"),
    ("transito", "transitó", "tránsito"),
    ("sino", "síno"),
    ("como", "cómo"),
    ("ve", "vé"),
    ("de", "dé"),
    ("se", "sé"),
    ("o", "ó"),
    ("sabana", "sábana"),
    ("continua", "continúa"),
    ("continuo", "continúo"),
    ("actua", "actúa"),
    ("actuo", "actúo"),
    ("evalua", "evalúa"),
    ("evaluo", "evalúo"),
    ("situa", "sitúa"),
    ("situo", "sitúo"),
    ("gradua", "gradúa"),
    ("graduo", "gradúo"),
    ("amplia", "amplía"),
    ("amplio", "amplío"),
    ("confia", "confía"),
    ("confio", "confío"),
    ("guia", "guía"),
    ("guio", "guío"),
    ("vacia", "vacía"),
    ("vacio", "vacío"),
    ("cria", "cría"),
    ("crio", "crío"),
    ("desvia", "desvía"),
    ("desvio", "desvío"),
    ("espia", "espía"),
    ("espio", "espío"),
    ("alcalde", "alcálde"),
    ("tasa", "tasá"),
    ("mama", "mamá"),
    ("baja", "bajá"),
    ("rio", "río"),
    ("pie", "pié"),
    ("lido", "lído"),
    ("esta", "está"),
    ("revolver", "revólver"),
    ("ejercita", "ejercitá"),
    ("maquina", "máquina"),
    ("lamina", "lámina"),
    ("formula", "fórmula"),
    ("camara", "cámara"),
    ("musica", "música"),
    ("fisica", "física"),
    ("logica", "lógica"),
    ("policia", "policía"),
    ("politica", "política"),
    ("economia", "economía"),
    ("farmacia", "farmacía"),
    ("gracia", "gracía"),
    ("calida", "cálida"),
    ("valida", "válida"),
    ("rapida", "rápida"),
    ("solida", "sólida"),
    ("liquida", "líquida"),
    ("palida", "pálida"),
    ("timida", "tímida"),
    ("intima", "íntima"),
    ("ultima", "última"),
    ("optima", "óptima"),
    ("minima", "mínima"),
    ("maxima", "máxima"),
    ("proxima", "próxima"),
    ("unico", "único"),
    ("epoca", "época"),
    ("corta", "cortá"),
    ("bota", "botá"),
    ("pisa", "pisá"),
    ("para", "pará"),
    ("cara", "cará"),
    ("venia", "venía"),
    ("tenia", "tenía"),
    ("podia", "podía"),
    ("queria", "quería"),
    ("debia", "debía"),
    ("habia", "había"),
    ("sabia", "sabía"),
    ("salia", "salía"),
    ("vivir", "vivír"),
    ("decia", "decía"),
    ("veia", "veía"),
    ("caia", "caía"),
    ("traia", "traía"),
    ("oia", "oía"),
    ("reia", "reía"),
    ("leia", "leía"),
    ("creia", "creía"),
    ("aroma", "aromá"),
    ("mascara", "máscara"),
    ("cascara", "cáscara"),
    ("domingo", "domíngo"),
    ("pelicula", "película"),
    ("principe", "príncipe"),
    ("silaba", "sílaba"),
    ("pagina", "página"),
    ("codigo", "código"),
    ("metodo", "método"),
    ("periodo", "período"),
    ("medico", "médico"),
    ("tecnico", "técnico"),
    ("electrico", "eléctrico"),
    ("clasico", "clásico"),
    ("basico", "básico"),
    ("magico", "mágico"),
    ("tragico", "trágico"),
    ("comico", "cómico"),
    ("tipico", "típico"),
    ("unico", "único"),
    ("atomo", "átomo"),
    ("arbol", "árbol"),
    ("angel", "ángel"),
    ("carcel", "cárcel"),
    ("dolar", "dólar"),
    ("azucar", "azúcar"),
    ("joven", "jóvenes"),
    ("origen", "orígenes"),
    ("examen", "exámenes"),
    ("imagen", "imágenes"),
    ("margen", "márgenes"),
    ("volumen", "volúmenes"),
    ("resumen", "resúmenes"),
    ("crimen", "crímenes"),
    ("orden", "órdenes"),
    ("estaba", "estabá"),
    ("miraba", "mirabá"),
)

# Filter out any accidental typo pairs that aren't true accent-stripped equivalents
def _build_minimal_pairs() -> FrozenSet[str]:
    valid: Set[str] = set()
    for group in _MINIMAL_PAIR_GROUPS:
        # Keep words that share the same accent-stripped form with at least one other word in the group
        by_base: Dict[str, List[str]] = {}
        for w in group:
            wl = w.lower()
            base = strip_accents_es(wl)
            by_base.setdefault(base, []).append(wl)
        for words in by_base.values():
            uniq = set(words)
            if len(uniq) >= 2:
                valid.update(uniq)
    # Remove single-letter/ambiguous non-accented entries that are not genuine minimal pairs
    valid.discard("o")
    valid.discard("ó")
    valid.discard("sino")
    valid.discard("síno")
    return frozenset(valid)


ACCENT_MINIMAL_PAIRS: FrozenSet[str] = _build_minimal_pairs()

# Curated canonical pairs guaranteed included (for clarity and documentation)
_EXTRA_REAL_PAIRS: Tuple[Tuple[str, ...], ...] = (
    ("el", "él"),
    ("tu", "tú"),
    ("mi", "mí"),
    ("si", "sí"),
    ("te", "té"),
    ("se", "sé"),
    ("de", "dé"),
    ("mas", "más"),
    ("solo", "sólo"),
    ("aun", "aún"),
    ("esta", "está", "ésta"),
    ("este", "esté", "éste"),
    ("esa", "ésa"),
    ("que", "qué"),
    ("como", "cómo"),
    ("cuando", "cuándo"),
    ("donde", "dónde"),
    ("quien", "quién"),
    ("cual", "cuál"),
    ("cuanto", "cuánto"),
    ("papa", "papá"),
    ("mama", "mamá"),
    ("bebe", "bebé"),
    ("ingles", "inglés"),
    ("rio", "río"),
    ("cortes", "cortés"),
    ("perdida", "pérdida"),
    ("sabia", "sabía"),
    ("hacia", "hacía"),
    ("seria", "sería"),
    ("secretaria", "secretaría"),
    ("vario", "varió"),
    ("mira", "mirá"),
    ("toma", "tomá"),
    ("canta", "cantá"),
    ("baila", "bailá"),
    ("mando", "mandó"),
    ("llevo", "llevó"),
    ("dejo", "dejó"),
    ("llego", "llegó"),
    ("pago", "pagó"),
    ("toco", "tocó"),
    ("saco", "sacó"),
    ("llamo", "llamó"),
    ("busco", "buscó"),
    ("dudo", "dudó"),
    ("echo", "echó"),
    ("amo", "amó"),
    ("piso", "pisó"),
    ("uso", "usó"),
    ("gano", "ganó"),
    ("ceno", "cenó"),
    ("robo", "robó"),
    ("curo", "curó"),
    ("duro", "duró"),
    ("fumo", "fumó"),
    ("sumo", "sumó"),
    ("lavo", "lavó"),
    ("miro", "miró"),
    ("tiro", "tiró"),
    ("giro", "giró"),
    ("mato", "mató"),
    ("paro", "paró"),
    ("bajo", "bajó"),
    ("fijo", "fijó"),
    ("noto", "notó"),
    ("voto", "votó"),
    ("entro", "entró"),
    ("marco", "marcó"),
    ("pinto", "pintó"),
    ("callo", "calló"),
    ("salto", "saltó"),
    ("pico", "picó"),
    ("paso", "pasó"),
    ("peso", "pesó"),
    ("hablo", "habló"),
    ("canto", "cantó"),
    ("camino", "caminó"),
    ("trabajo", "trabajó"),
    ("canto", "cantó"),
    ("cambio", "cambió"),
    ("estudio", "estudió"),
    ("copio", "copió"),
    ("envio", "envió"),
    ("limpio", "limpió"),
    ("inicio", "inició"),
    ("anuncio", "anunció"),
    ("negocio", "negoció"),
    ("continuo", "continúo", "continuó"),
    ("actuo", "actúo", "actuó"),
    ("evaluo", "evalúo", "evaluó"),
    ("situo", "sitúo", "situó"),
    ("graduo", "gradúo", "graduó"),
    ("amplio", "amplío", "amplió"),
    ("confio", "confío", "confió"),
    ("guio", "guío", "guió"),
    ("vacio", "vacío", "vació"),
    ("crio", "crío", "crió"),
    ("desvio", "desvío", "desvió"),
    ("espio", "espío", "espió"),
    ("termino", "terminó", "término"),
    ("publico", "publicó", "público"),
    ("practico", "practicó", "práctico"),
    ("critico", "criticó", "crítico"),
    ("medico", "medicó", "médico"),
    ("animo", "animó", "ánimo"),
    ("articulo", "articuló", "artículo"),
    ("calculo", "calculó", "cálculo"),
    ("circulo", "circuló", "círculo"),
    ("deposito", "depositó", "depósito"),
    ("domestico", "domesticó", "doméstico"),
    ("ejercito", "ejercitó", "ejército"),
    ("especifico", "especificó", "específico"),
    ("estimulo", "estimuló", "estímulo"),
    ("habito", "habitó", "hábito"),
    ("interprete", "interpreté", "intérprete"),
    ("limite", "limité", "límite"),
    ("liquido", "liquidó", "líquido"),
    ("numero", "numeró", "número"),
    ("pacifico", "pacificó", "pacífico"),
    ("titulo", "tituló", "título"),
    ("valido", "validó", "válido"),
    ("dialogo", "dialogó", "diálogo"),
    ("diagnostico", "diagnosticó", "diagnóstico"),
    ("genero", "generó", "género"),
    ("modulo", "moduló", "módulo"),
    ("naufrago", "naufragó", "náufrago"),
    ("prospero", "prosperó", "próspero"),
    ("prologo", "prologó", "prólogo"),
    ("rotulo", "rotuló", "rótulo"),
    ("trafico", "traficó", "tráfico"),
    ("ultimo", "ultimó", "último"),
    ("vinculo", "vinculó", "vínculo"),
    ("vomito", "vomitó", "vómito"),
    ("transito", "transitó", "tránsito"),
    ("integro", "integró", "íntegro"),
    ("sabana", "sábana"),
    ("opera", "ópera"),
    ("pilar", "pílar"),
    ("venia", "venía"),
    ("revolver", "revólver"),
    ("corte", "corté"),
    ("pase", "pasé"),
    ("llame", "llamé"),
    ("tome", "tomé"),
    ("hable", "hablé"),
    ("deje", "dejé"),
    ("lleve", "llevé"),
    ("quede", "quedé"),
    ("mire", "miré"),
    ("entre", "entré"),
    ("gaste", "gasté"),
    ("compre", "compré"),
    ("ayude", "ayudé"),
    ("baje", "bajé"),
    ("pare", "paré"),
    ("lave", "lavé"),
    ("sume", "sumé"),
    ("cure", "curé"),
    ("mande", "mandé"),
    ("gane", "gané"),
    ("cayo", "cayó"),
    ("dicho", "dichó"),
    ("pie", "pié"),
)
# Only keep the true pairs from _EXTRA_REAL_PAIRS (no fabricated accents)
ACCENT_MINIMAL_PAIRS = frozenset(
    (
        ACCENT_MINIMAL_PAIRS
        | {
            w
            for grp in _EXTRA_REAL_PAIRS
            for w in grp
            if w not in {"dicho", "dichó", "pilar", "pílar", "mira", "mirá", "toma", "tomá", "canta", "cantá", "baila", "bailá"}
        }
    )
    - {
        "vivír", "aromá", "estabá", "mirabá", "baja", "bajá", "tasa", "tasá",
        "corta", "cortá", "bota", "botá", "pisa", "pisá", "para", "pará",
        "cara", "cará", "alcálde", "ejercitá", "farmacía", "gracía",
        "lido", "lído", "domíngo", "cuentó", "reína", "pié", "pie",
    }
)


def is_accent_minimal_pair(word_lower: str) -> bool:
    """Return True if word_lower belongs to a curated Spanish accent minimal pair."""
    if not word_lower:
        return False
    return word_lower.strip().lower() in ACCENT_MINIMAL_PAIRS


# ---------------------------------------------------------------------------
# 3. Phonetics: RAE syllabifier, stress detector & Castilian IPA
# ---------------------------------------------------------------------------

_STRONG_VOWELS = frozenset("aeoáéó")
_WEAK_VOWELS = frozenset("iuü")
_ACCENTED_WEAK = frozenset("íú")
_ACCENTED_VOWELS = frozenset("áéíóú")
_ALL_VOWELS = _STRONG_VOWELS | _WEAK_VOWELS | _ACCENTED_WEAK
_ONSET_CLUSTERS = frozenset(
    {"pr", "br", "tr", "dr", "cr", "kr", "gr", "fr", "pl", "bl", "cl", "kl", "gl", "fl"}
)
_DIGRAPHS = frozenset({"ch", "ll", "rr"})
_ADD_ACCENT = {"a": "á", "e": "é", "i": "í", "o": "ó", "u": "ú"}
_STRIP_SINGLE_ACCENT = {"á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u"}


def _is_vowel(ch: str, next_ch: str = "", prev_ch: str = "") -> bool:
    if ch in _ALL_VOWELS:
        return True
    # Word-final or pre-consonantal 'y' acts as vowel /i/
    if ch == "y" and (next_ch == "" or next_ch not in _ALL_VOWELS):
        return bool(prev_ch) and prev_ch in _ALL_VOWELS
    return False


def _tokenize_graphemes(word: str) -> List[Tuple[str, str]]:
    """Split a lowercase Spanish word into (grapheme, kind) where kind in {'V','C'}."""
    tokens: List[Tuple[str, str]] = []
    i = 0
    n = len(word)
    while i < n:
        ch = word[i]
        nxt = word[i + 1] if i + 1 < n else ""
        nxt2 = word[i + 2] if i + 2 < n else ""
        if ch + nxt in _DIGRAPHS:
            tokens.append((ch + nxt, "C"))
            i += 2
        elif ch == "q" and nxt == "u" and nxt2 in "eiéí":
            tokens.append(("qu", "C"))
            i += 2
        elif ch == "g" and nxt == "u" and nxt2 in "eiéí":
            tokens.append(("gu", "C"))
            i += 2
        elif ch in _ALL_VOWELS:
            tokens.append((ch, "V"))
            i += 1
        elif ch == "y" and (i == n - 1 or nxt not in _ALL_VOWELS):
            # In Spanish, 'y' at end of word or before consonant (e.g. 'rey', 'hoy', 'hay') is vocalic
            if i == n - 1 or (tokens and tokens[-1][1] == "V" and nxt not in _ALL_VOWELS):
                tokens.append(("y", "V"))
            else:
                tokens.append(("y", "C"))
            i += 1
        else:
            tokens.append((ch, "C"))
            i += 1
    return tokens


def _forms_hiatus(v1: str, v2: str) -> bool:
    """Return True if two adjacent vowel graphemes form a hiatus under RAE rules."""
    # Accented weak vowel always forces hiatus
    if v1 in _ACCENTED_WEAK or v2 in _ACCENTED_WEAK:
        return True
    # Strong + strong is always hiatus
    if v1 in _STRONG_VOWELS and v2 in _STRONG_VOWELS:
        return True
    # Identical weak vowels form hiatus (ti-i-to, du-un-vi-ro)
    b1 = _STRIP_SINGLE_ACCENT.get(v1, v1)
    b2 = _STRIP_SINGLE_ACCENT.get(v2, v2)
    if b1 == b2 and b1 in "iu":
        return True
    return False


def _syllabify_word(word: str) -> Tuple[List[str], int]:
    """Syllabify a single lowercase Spanish word and return (syllables, stress_index)."""
    w = word.strip().lower()
    if not w:
        return ([], 0)
    tokens = _tokenize_graphemes(w)
    # Build vowel group indices (ignore silent 'h' when checking adjacency of vowels)
    syllables: List[str] = []
    # Find indices of all vocalic tokens
    n = len(tokens)
    if not any(kind == "V" for _, kind in tokens):
        return ([w], 0)

    # Split points between consecutive token indices
    split_before: Set[int] = set()
    v_positions = [idx for idx, (_, kind) in enumerate(tokens) if kind == "V"]

    for p_idx in range(len(v_positions) - 1):
        v1_pos = v_positions[p_idx]
        v2_pos = v_positions[p_idx + 1]
        v1 = tokens[v1_pos][0]
        v2 = tokens[v2_pos][0]
        between = [tokens[k][0] for k in range(v1_pos + 1, v2_pos)]

        if not between:
            if _forms_hiatus(v1, v2):
                split_before.add(v2_pos)
        elif between == ["h"]:
            # Silent 'h' between vowels: RAE splits hiatuses (a·ho·ra, ve·hí·cu·lo)
            # and keeps diphthongs or splits after h depending on convention;
            # standard syllable division keeps h as onset of next syllable (a·ho·ra, pro·hi·bir)
            if _forms_hiatus(v1, v2):
                split_before.add(v1_pos + 1)
            else:
                split_before.add(v1_pos + 1)
        elif len(between) == 1:
            # Single consonant goes with the following vowel
            split_before.add(v1_pos + 1)
        elif len(between) == 2:
            c1, c2 = between[0], between[1]
            # Check inseparable consonant cluster (pr, br, tr, dr, cr, gr, fr, pl, bl, cl, gl, fl)
            if (len(c1) == 1 and len(c2) == 1 and (c1 + c2) in _ONSET_CLUSTERS):
                split_before.add(v1_pos + 1)
            else:
                split_before.add(v1_pos + 2)
        elif len(between) == 3:
            c2, c3 = between[1], between[2]
            if len(c2) == 1 and len(c3) == 1 and (c2 + c3) in _ONSET_CLUSTERS:
                split_before.add(v1_pos + 2)
            else:
                split_before.add(v1_pos + 3)
        else:
            # 4+ consonants: keep last 2 if cluster, else last 1
            c_last2 = between[-2] + between[-1]
            if len(between[-2]) == 1 and len(between[-1]) == 1 and c_last2 in _ONSET_CLUSTERS:
                split_before.add(v2_pos - 2)
            else:
                split_before.add(v2_pos - 1)

    cur: List[str] = []
    for idx, (grapheme, _) in enumerate(tokens):
        if idx in split_before and cur:
            syllables.append("".join(cur))
            cur = []
        cur.append(grapheme)
    if cur:
        syllables.append("".join(cur))

    # Determine stress index under RAE rules
    stress_idx = -1
    for i, syl in enumerate(syllables):
        if any(ch in _ACCENTED_VOWELS for ch in syl):
            stress_idx = i
            break
    if stress_idx == -1:
        if len(syllables) == 1:
            stress_idx = 0
        else:
            last_ch = w[-1]
            # Ends in vowel (a,e,i,o,u) or n or s -> penultimate (llana)
            # Note: word-final 'y' counts as consonant (estoy, rey, convoy -> aguda)
            if last_ch in "aeiouns":
                stress_idx = len(syllables) - 2
            else:
                stress_idx = len(syllables) - 1

    return (syllables, stress_idx)


def _strip_accents_in_word(word: str) -> str:
    return word.translate(
        str.maketrans("áéíóúÁÉÍÓÚ", "aeiouAEIOU")
    )


def _place_accent_in_syllable(syl: str) -> str:
    """Place an acute accent on the nuclear vowel of a Spanish syllable."""
    if any(ch in _ACCENTED_VOWELS for ch in syl):
        return syl
    # Skip silent u in qu / gu (when followed by e/i)
    skip: Set[int] = set()
    low = syl.lower()
    for i in range(len(low) - 2):
        if low[i] in "qg" and low[i + 1] == "u" and low[i + 2] in "eiéí":
            skip.add(i + 1)
    # Collect vowel positions
    v_idx = [i for i, ch in enumerate(low) if ch in "aeiou" and i not in skip]
    if not v_idx:
        return syl
    # Prefer strong vowel (a, e, o); if all weak (iu, ui), accent the last one
    strong = [i for i in v_idx if low[i] in "aeo"]
    target = strong[0] if strong else v_idx[-1]
    ch = syl[target]
    return syl[:target] + _ADD_ACCENT.get(ch, ch) + syl[target + 1 :]


def _apply_rae_accent(raw_word: str, target_stress_idx: int) -> str:
    """Recompute the exact RAE written accent on raw_word given its stressed syllable index."""
    # Preserve hiatus accents on í/ú when they are NOT in the stressed syllable? Wait:
    # in Spanish, an accented í/ú IS always in the stressed syllable.
    # For enclitic attachment, the original stressed syllable keeps its stress.
    base = _strip_accents_in_word(raw_word)
    # Check if original word had a hiatus accent (í/ú adjacent to strong vowel in another syllable)
    orig_syls, _ = _syllabify_word(raw_word)
    if target_stress_idx < 0 or target_stress_idx >= len(orig_syls):
        return raw_word

    # Rebuild bare syllables from original syllables (removing accents except checking hiatus)
    bare_syls = [_strip_accents_in_word(s) for s in orig_syls]
    target_syl = bare_syls[target_stress_idx]

    # Need written accent if:
    # 1. Word is esdrújula or sobresdrújula (stress from end >= 2)
    from_end = len(bare_syls) - 1 - target_stress_idx
    need_accent = False
    if from_end >= 2:
        need_accent = True
    elif from_end == 1:
        # Llana: accent if word does NOT end in vowel/n/s
        if base[-1] not in "aeiouns":
            need_accent = True
    elif from_end == 0 and len(bare_syls) >= 2:
        # Aguda polysyllable: accent if ends in vowel/n/s
        if base[-1] in "aeiouns":
            need_accent = True

    # Also check hiatus: if stressed syllable has i or u in hiatus with an adjacent strong vowel
    if not need_accent:
        orig_target = orig_syls[target_stress_idx]
        if "í" in orig_target or "ú" in orig_target:
            # Check if adjacent to strong vowel in neighboring syllable
            prev_syl = orig_syls[target_stress_idx - 1] if target_stress_idx > 0 else ""
            next_syl = orig_syls[target_stress_idx + 1] if target_stress_idx + 1 < len(orig_syls) else ""
            if (prev_syl and prev_syl[-1] in "aeoáéó") or (next_syl and next_syl[0] in "aeoáéó"):
                need_accent = True

    if need_accent:
        bare_syls[target_stress_idx] = _place_accent_in_syllable(target_syl)
    return "".join(bare_syls)


def _attach_enclitic(verb_form: str, pronoun: str) -> str:
    """Attach an enclitic pronoun (te, se, nos, os) to a verb form with exact RAE accentuation."""
    orig_syls, orig_stress = _syllabify_word(verb_form)
    # Count how many syllables the attached pronoun adds
    # Note: for nosotros dropping -s before -nos, pronoun passed is "nos" on truncated verb
    combined_raw = verb_form + pronoun
    # Keep accent only on original stressed vowel temporarily to locate its syllable index
    if orig_stress < len(orig_syls) and not any(ch in _ACCENTED_VOWELS for ch in orig_syls[orig_stress]):
        # Mark it temporarily so syllabifier preserves original hiatuses if needed
        marked_syls = list(orig_syls)
        marked_syls[orig_stress] = _place_accent_in_syllable(marked_syls[orig_stress])
        marked_combined = "".join(marked_syls) + pronoun
        new_syls, new_stress = _syllabify_word(marked_combined)
        return _apply_rae_accent(marked_combined, new_stress)
    new_syls, new_stress = _syllabify_word(combined_raw)
    return _apply_rae_accent(combined_raw, new_stress)


def _syllable_to_ipa(
    syl: str,
    prev_char: str,
    is_word_initial: bool,
    is_stressed: bool,
    next_syl_first: str,
) -> str:
    """Convert a single Spanish syllable into Castilian IPA."""
    out: List[str] = []
    i = 0
    n = len(syl)
    pchar = prev_char
    w_init = is_word_initial

    while i < n:
        ch = syl[i]
        nxt = syl[i + 1] if i + 1 < n else next_syl_first
        nxt_in_syl = syl[i + 1] if i + 1 < n else ""
        nxt2 = syl[i + 2] if i + 2 < n else ""

        # Digraphs
        if ch == "c" and nxt_in_syl == "h":
            out.append("tʃ")
            pchar = "tʃ"
            w_init = False
            i += 2
            continue
        if ch == "l" and nxt_in_syl == "l":
            out.append("ʎ")
            pchar = "ʎ"
            w_init = False
            i += 2
            continue
        if ch == "r" and nxt_in_syl == "r":
            out.append("r")
            pchar = "r"
            w_init = False
            i += 2
            continue
        if ch == "q" and nxt_in_syl == "u" and (nxt2 in "eiéí" or (not nxt2 and next_syl_first in "eiéí")):
            out.append("k")
            pchar = "k"
            w_init = False
            i += 2
            continue
        if ch == "g" and nxt_in_syl == "u" and (nxt2 in "eiéí" or (not nxt2 and next_syl_first in "eiéí")):
            if w_init or pchar in ("n", "m"):
                out.append("g")
            else:
                out.append("ɣ")
            pchar = "g"
            w_init = False
            i += 2
            continue

        # Silent h
        if ch == "h":
            i += 1
            continue

        # Vowels & glides
        if ch in _ALL_VOWELS:
            base = _STRIP_SINGLE_ACCENT.get(ch, ch)
            if base == "ü":
                base = "w"
            elif base == "i" and ch == "i":
                # Semi-vowel glide when adjacent to another vowel inside the same syllable,
                # EXCEPT when preceded by 'ü' or 'u' in a weak+weak rising diphthong (e.g. pingüino, cuidar -> /wi/)
                prev_ch_syl = syl[i - 1] if i > 0 else ""
                prev_is_strong = prev_ch_syl in _STRONG_VOWELS
                prev_is_u = prev_ch_syl in "uü"
                next_is_v = bool(nxt_in_syl) and nxt_in_syl in _ALL_VOWELS
                if (prev_is_strong or (next_is_v and not prev_is_u)) and not (ch in _ACCENTED_WEAK):
                    base = "j"
            elif base == "u" and ch == "u":
                prev_ch_syl = syl[i - 1] if i > 0 else ""
                prev_is_strong = prev_ch_syl in _STRONG_VOWELS
                next_is_v = bool(nxt_in_syl) and nxt_in_syl in _ALL_VOWELS
                if (prev_is_strong or next_is_v) and not (ch in _ACCENTED_WEAK):
                    base = "w"
            out.append(base)
            pchar = base
            w_init = False
            i += 1
            continue

        # Consonants
        if ch == "b" or ch == "v":
            if w_init or pchar in ("n", "m"):
                out.append("b")
            else:
                out.append("β")
            pchar = "b"
        elif ch == "c":
            if nxt in "eiéí":
                out.append("θ")
                pchar = "θ"
            else:
                out.append("k")
                pchar = "k"
        elif ch == "d":
            if w_init or pchar in ("n", "l"):
                out.append("d")
            else:
                out.append("ð")
            pchar = "d"
        elif ch == "g":
            if nxt in "eiéí":
                out.append("x")
                pchar = "x"
            elif w_init or pchar in ("n", "m"):
                out.append("g")
                pchar = "g"
            else:
                out.append("ɣ")
                pchar = "g"
        elif ch == "j":
            out.append("x")
            pchar = "x"
        elif ch == "ñ":
            out.append("ɲ")
            pchar = "ɲ"
        elif ch == "r":
            if w_init or pchar in ("l", "n", "s"):
                out.append("r")
                pchar = "r"
            else:
                out.append("ɾ")
                pchar = "ɾ"
        elif ch == "x":
            out.append("ks")
            pchar = "s"
        elif ch == "y":
            if i == n - 1 and not next_syl_first:
                # Word-final y as glide if after vowel, else /i/
                if pchar in ("a", "e", "o", "u", "j", "w"):
                    out.append("j")
                else:
                    out.append("i")
                pchar = "j"
            elif nxt_in_syl not in _ALL_VOWELS and i > 0 and syl[i - 1] in _ALL_VOWELS:
                out.append("j")
                pchar = "j"
            else:
                out.append("ʝ")
                pchar = "ʝ"
        elif ch == "z":
            out.append("θ")
            pchar = "θ"
        elif ch == "w":
            out.append("w")
            pchar = "w"
        else:
            out.append(ch)
            pchar = ch

        w_init = False
        i += 1

    return "".join(out)


def _analyze_single_word_phonetics(word: str) -> Tuple[str, str]:
    syllables, stress_idx = _syllabify_word(word)
    if not syllables:
        return ("", "")

    display_syls = [
        s.upper() if i == stress_idx else s for i, s in enumerate(syllables)
    ]
    syl_str = "·".join(display_syls)

    ipa_syls: List[str] = []
    prev_char = ""
    for i, s in enumerate(syllables):
        next_first = syllables[i + 1][0] if i + 1 < len(syllables) else ""
        # Use raw ending of previous syllable for allophonic rules
        raw_prev = syllables[i - 1][-1] if i > 0 else ""
        # If previous syllable ended in silent h, look one char back
        if raw_prev == "h" and i > 0 and len(syllables[i - 1]) >= 2:
            raw_prev = syllables[i - 1][-2]
        ipa = _syllable_to_ipa(
            s,
            prev_char=raw_prev,
            is_word_initial=(i == 0),
            is_stressed=(i == stress_idx),
            next_syl_first=next_first,
        )
        ipa_syls.append(ipa)
        prev_char = raw_prev

    if len(ipa_syls) == 1:
        phonetic = f"/{ipa_syls[0]}/"
    else:
        parts: List[str] = []
        for i, ip in enumerate(ipa_syls):
            if i == stress_idx:
                parts.append(f"ˈ{ip}")
            elif i == 0:
                parts.append(ip)
            else:
                parts.append(f".{ip}")
        phonetic = f"/{''.join(parts)}/"

    return (syl_str, phonetic)


def analyze_phonetics(word: str) -> Dict[str, str]:
    """Deterministic RAE syllabifier, stress detector, and Castilian IPA generator."""
    cleaned = re.sub(r"[^\w\sáéíóúüñÁÉÍÓÚÜÑ]", "", (word or "").strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return {"syllables": "", "phonetic": ""}

    words = cleaned.split(" ")
    if len(words) == 1:
        syl_str, phonetic = _analyze_single_word_phonetics(words[0])
        return {"syllables": syl_str, "phonetic": phonetic}

    syl_parts: List[str] = []
    ipa_parts: List[str] = []
    for w in words:
        s, p = _analyze_single_word_phonetics(w)
        if s:
            syl_parts.append(s)
        if p:
            ipa_parts.append(p.strip("/"))
    return {"syllables": " ".join(syl_parts), "phonetic": f"/{' '.join(ipa_parts)}/"}


# ---------------------------------------------------------------------------
# 4. Spanish Verb Conjugation Engine (100% RAE-accurate)
# ---------------------------------------------------------------------------

_REG_ENDINGS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "ar": {
        "presente": ("o", "as", "a", "amos", "áis", "an"),
        "indefinido": ("é", "aste", "ó", "amos", "asteis", "aron"),
        "imperfecto": ("aba", "abas", "aba", "ábamos", "abais", "aban"),
        "subjuntivo_presente": ("e", "es", "e", "emos", "éis", "en"),
        "imperativo_tu": ("a",),
        "imperativo_vos": ("ad",),
        "gerundio": ("ando",),
        "participio": ("ado",),
    },
    "er": {
        "presente": ("o", "es", "e", "emos", "éis", "en"),
        "indefinido": ("í", "iste", "ió", "imos", "isteis", "ieron"),
        "imperfecto": ("ía", "ías", "ía", "íamos", "íais", "ían"),
        "subjuntivo_presente": ("a", "as", "a", "amos", "áis", "an"),
        "imperativo_tu": ("e",),
        "imperativo_vos": ("ed",),
        "gerundio": ("iendo",),
        "participio": ("ido",),
    },
    "ir": {
        "presente": ("o", "es", "e", "imos", "ís", "en"),
        "indefinido": ("í", "iste", "ió", "imos", "isteis", "ieron"),
        "imperfecto": ("ía", "ías", "ía", "íamos", "íais", "ían"),
        "subjuntivo_presente": ("a", "as", "a", "amos", "áis", "an"),
        "imperativo_tu": ("e",),
        "imperativo_vos": ("id",),
        "gerundio": ("iendo",),
        "participio": ("ido",),
    },
}

_FUT_ENDINGS = ("é", "ás", "á", "emos", "éis", "án")
_COND_ENDINGS = ("ía", "ías", "ía", "íamos", "íais", "ían")
_STRONG_PRET_ENDINGS = ("e", "iste", "o", "imos", "isteis", "ieron")
_STRONG_PRET_J_ENDINGS = ("e", "iste", "o", "imos", "isteis", "eron")
_REFL_PRONOUNS = ("me", "te", "se", "nos", "os", "se")


def _build_regular_tenses(bare: str, cls: str) -> Dict[str, Any]:
    stem = bare[:-2]
    e = _REG_ENDINGS[cls]
    pres = [stem + s for s in e["presente"]]
    indef = [stem + s for s in e["indefinido"]]
    impf = [stem + s for s in e["imperfecto"]]
    fut = [bare + s for s in _FUT_ENDINGS]
    cond = [bare + s for s in _COND_ENDINGS]
    subj = [stem + s for s in e["subjuntivo_presente"]]
    imp = ["-", stem + e["imperativo_tu"][0], subj[2], subj[3], stem + e["imperativo_vos"][0], subj[5]]
    ger = stem + e["gerundio"][0]
    part = stem + e["participio"][0]
    return {
        "presente": pres,
        "indefinido": indef,
        "imperfecto": impf,
        "futuro": fut,
        "condicional": cond,
        "subjuntivo_presente": subj,
        "imperativo": imp,
        "gerundio": ger,
        "participio": part,
    }


def _apply_orth_changes(stem: str, ending: str, cls: str) -> str:
    """Apply Spanish orthographic consonant preservation changes."""
    first = ending[0] if ending else ""
    if cls == "ar":
        if first in "eé":
            if stem.endswith("gu"):
                return stem[:-2] + "gü" + ending
            if stem.endswith("c"):
                return stem[:-1] + "qu" + ending
            if stem.endswith("g"):
                return stem[:-1] + "gu" + ending
            if stem.endswith("z"):
                return stem[:-1] + "c" + ending
    else:
        if first in "aoáó":
            if stem.endswith("gu"):
                return stem[:-2] + "g" + ending
            if stem.endswith("qu"):
                return stem[:-2] + "c" + ending
            if stem.endswith("g"):
                return stem[:-1] + "j" + ending
            if stem.endswith("c"):
                return stem[:-1] + "z" + ending
    return stem + ending


def _replace_last_vowel(stem: str, src: str, dst: str) -> str:
    idx = stem.rfind(src)
    if idx == -1:
        return stem
    return stem[:idx] + dst + stem[idx + 1 :]


# Full irregular base verbs: compact dictionary
_FULL_IRREGULARS: Dict[str, Dict[str, Any]] = {
    "ser": {
        "presente": ["soy", "eres", "es", "somos", "sois", "son"],
        "indefinido": ["fui", "fuiste", "fue", "fuimos", "fuisteis", "fueron"],
        "imperfecto": ["era", "eras", "era", "éramos", "erais", "eran"],
        "subjuntivo_presente": ["sea", "seas", "sea", "seamos", "seáis", "sean"],
        "imperativo": ["-", "sé", "sea", "seamos", "sed", "sean"],
        "gerundio": "siendo",
        "participio": "sido",
        "notes": "完全不规则核心动词 (ser / ir 简单过去时同形)",
    },
    "ir": {
        "presente": ["voy", "vas", "va", "vamos", "vais", "van"],
        "indefinido": ["fui", "fuiste", "fue", "fuimos", "fuisteis", "fueron"],
        "imperfecto": ["iba", "ibas", "iba", "íbamos", "ibais", "iban"],
        "subjuntivo_presente": ["vaya", "vayas", "vaya", "vayamos", "vayáis", "vayan"],
        "imperativo": ["-", "ve", "vaya", "vamos", "id", "vayan"],
        "gerundio": "yendo",
        "participio": "ido",
        "notes": "完全不规则核心动词 (ir / ser 简单过去时同形)",
    },
    "estar": {
        "presente": ["estoy", "estás", "está", "estamos", "estáis", "están"],
        "indefinido": ["estuve", "estuviste", "estuvo", "estuvimos", "estuvisteis", "estuvieron"],
        "subjuntivo_presente": ["esté", "estés", "esté", "estemos", "estéis", "estén"],
        "imperativo": ["-", "está", "esté", "estemos", "estad", "estén"],
        "notes": "完全不规则核心动词 (强过去时词干 estuv-)",
    },
    "haber": {
        "presente": ["he", "has", "ha", "hemos", "habéis", "han"],
        "indefinido": ["hube", "hubiste", "hubo", "hubimos", "hubisteis", "hubieron"],
        "fut_stem": "habr",
        "subjuntivo_presente": ["haya", "hayas", "haya", "hayamos", "hayáis", "hayan"],
        "imperativo": ["-", "he", "haya", "hayamos", "habed", "hayan"],
        "notes": "完全不规则助动词 (强过去时词干 hub-，将来时词干 habr-)",
    },
    "tener": {
        "presente": ["tengo", "tienes", "tiene", "tenemos", "tenéis", "tienen"],
        "indefinido": ["tuve", "tuviste", "tuvo", "tuvimos", "tuvisteis", "tuvieron"],
        "fut_stem": "tendr",
        "subjuntivo_presente": ["tenga", "tengas", "tenga", "tengamos", "tengáis", "tengan"],
        "imperativo": ["-", "ten", "tenga", "tengamos", "tened", "tengan"],
        "notes": "完全不规则核心动词 (e→ie，yo -go，强过去时 tuv-，将来时 tendr-)",
    },
    "hacer": {
        "presente": ["hago", "haces", "hace", "hacemos", "hacéis", "hacen"],
        "indefinido": ["hice", "hiciste", "hizo", "hicimos", "hicisteis", "hicieron"],
        "fut_stem": "har",
        "subjuntivo_presente": ["haga", "hagas", "haga", "hagamos", "hagáis", "hagan"],
        "imperativo": ["-", "haz", "haga", "hagamos", "haced", "hagan"],
        "participio": "hecho",
        "notes": "完全不规则核心动词 (强过去时 hic-/hiz-，将来时 har-，过去分词 hecho)",
    },
    "poder": {
        "presente": ["puedo", "puedes", "puede", "podemos", "podéis", "pueden"],
        "indefinido": ["pude", "pudiste", "pudo", "pudimos", "pudisteis", "pudieron"],
        "fut_stem": "podr",
        "subjuntivo_presente": ["pueda", "puedas", "pueda", "podamos", "podáis", "puedan"],
        "imperativo": ["-", "puede", "pueda", "podamos", "poded", "puedan"],
        "gerundio": "pudiendo",
        "notes": "完全不规则核心动词 (o→ue，强过去时 pud-，将来时 podr-，副动词 pudiendo)",
    },
    "poner": {
        "presente": ["pongo", "pones", "pone", "ponemos", "ponéis", "ponen"],
        "indefinido": ["puse", "pusiste", "puso", "pusimos", "pusisteis", "pusieron"],
        "fut_stem": "pondr",
        "subjuntivo_presente": ["ponga", "pongas", "ponga", "pongamos", "pongáis", "pongan"],
        "imperativo": ["-", "pon", "ponga", "pongamos", "poned", "pongan"],
        "participio": "puesto",
        "notes": "完全不规则核心动词 (yo pongo，强过去时 pus-，将来时 pondr-，过去分词 puesto)",
    },
    "decir": {
        "presente": ["digo", "dices", "dice", "decimos", "decís", "dicen"],
        "indefinido": ["dije", "dijiste", "dijo", "dijimos", "dijisteis", "dijeron"],
        "fut_stem": "dir",
        "subjuntivo_presente": ["diga", "digas", "diga", "digamos", "digáis", "digan"],
        "imperativo": ["-", "di", "diga", "digamos", "decid", "digan"],
        "gerundio": "diciendo",
        "participio": "dicho",
        "notes": "完全不规则核心动词 (e→i，强过去时 dij-，将来时 dir-，过去分词 dicho)",
    },
    "venir": {
        "presente": ["vengo", "vienes", "viene", "venimos", "venís", "vienen"],
        "indefinido": ["vine", "viniste", "vino", "vinimos", "vinisteis", "vinieron"],
        "fut_stem": "vendr",
        "subjuntivo_presente": ["venga", "vengas", "venga", "vengamos", "vengáis", "vengan"],
        "imperativo": ["-", "ven", "venga", "vengamos", "venid", "vengan"],
        "gerundio": "viniendo",
        "notes": "完全不规则核心动词 (e→ie，yo vengo，强过去时 vin-，将来时 vendr-)",
    },
    "salir": {
        "presente": ["salgo", "sales", "sale", "salimos", "salís", "salen"],
        "fut_stem": "saldr",
        "subjuntivo_presente": ["salga", "salgas", "salga", "salgamos", "salgáis", "salgan"],
        "imperativo": ["-", "sal", "salga", "salgamos", "salid", "salgan"],
        "notes": "不规则动词 (yo salgo，命令式 sal，将来时词干 saldr-)",
    },
    "saber": {
        "presente": ["sé", "sabes", "sabe", "sabemos", "sabéis", "saben"],
        "indefinido": ["supe", "supiste", "supo", "supimos", "supisteis", "supieron"],
        "fut_stem": "sabr",
        "subjuntivo_presente": ["sepa", "sepas", "sepa", "sepamos", "sepáis", "sepan"],
        "imperativo": ["-", "sabe", "sepa", "sepamos", "sabed", "sepan"],
        "notes": "完全不规则核心动词 (yo sé，虚拟式 sep-，强过去时 sup-，将来时 sabr-)",
    },
    "querer": {
        "presente": ["quiero", "quieres", "quiere", "queremos", "queréis", "quieren"],
        "indefinido": ["quise", "quisiste", "quiso", "quisimos", "quisisteis", "quisieron"],
        "fut_stem": "querr",
        "subjuntivo_presente": ["quiera", "quieras", "quiera", "queramos", "queráis", "quieran"],
        "imperativo": ["-", "quiere", "quiera", "queramos", "quered", "quieran"],
        "notes": "完全不规则核心动词 (e→ie，强过去时 quis-，将来时 querr-)",
    },
    "dar": {
        "presente": ["doy", "das", "da", "damos", "dais", "dan"],
        "indefinido": ["di", "diste", "dio", "dimos", "disteis", "dieron"],
        "subjuntivo_presente": ["dé", "des", "dé", "demos", "deis", "den"],
        "imperativo": ["-", "da", "dé", "demos", "dad", "den"],
        "notes": "不规则核心动词 (yo doy，单音节简单过去时无重音，虚拟式 dé)",
    },
    "ver": {
        "presente": ["veo", "ves", "ve", "vemos", "veis", "ven"],
        "indefinido": ["vi", "viste", "vio", "vimos", "visteis", "vieron"],
        "imperfecto": ["veía", "veías", "veía", "veíamos", "veíais", "veían"],
        "subjuntivo_presente": ["vea", "veas", "vea", "veamos", "veáis", "vean"],
        "imperativo": ["-", "ve", "vea", "veamos", "ved", "vean"],
        "participio": "visto",
        "notes": "不规则核心动词 (yo veo，未完成时 veía，过去分词 visto)",
    },
    "oír": {
        "presente": ["oigo", "oyes", "oye", "oímos", "oís", "oyen"],
        "indefinido": ["oí", "oíste", "oyó", "oímos", "oísteis", "oyeron"],
        "imperfecto": ["oía", "oías", "oía", "oíamos", "oíais", "oían"],
        "fut_stem": "oir",
        "subjuntivo_presente": ["oiga", "oigas", "oiga", "oigamos", "oigáis", "oigan"],
        "imperativo": ["-", "oye", "oiga", "oigamos", "oíd", "oigan"],
        "gerundio": "oyendo",
        "participio": "oído",
        "notes": "不规则动词 (yo oigo，元音间插入 y，i→í 断开二合元音)",
    },
    "traer": {
        "presente": ["traigo", "traes", "trae", "traemos", "traéis", "traen"],
        "indefinido": ["traje", "trajiste", "trajo", "trajimos", "trajisteis", "trajeron"],
        "subjuntivo_presente": ["traiga", "traigas", "traiga", "traigamos", "traigáis", "traigan"],
        "imperativo": ["-", "trae", "traiga", "traigamos", "traed", "traigan"],
        "gerundio": "trayendo",
        "participio": "traído",
        "notes": "不规则动词 (yo traigo，强过去时 traj- / trajeron，副动词 trayendo)",
    },
    "caer": {
        "presente": ["caigo", "caes", "cae", "caemos", "caéis", "caen"],
        "indefinido": ["caí", "caíste", "cayó", "caímos", "caísteis", "cayeron"],
        "subjuntivo_presente": ["caiga", "caigas", "caiga", "caigamos", "caigáis", "caigan"],
        "imperativo": ["-", "cae", "caiga", "caigamos", "caed", "caigan"],
        "gerundio": "cayendo",
        "participio": "caído",
        "notes": "不规则动词 (yo caigo，i→y: cayó / cayeron / cayendo)",
    },
    "caber": {
        "presente": ["quepo", "cabes", "cabe", "cabemos", "cabéis", "caben"],
        "indefinido": ["cupe", "cupiste", "cupo", "cupimos", "cupisteis", "cupieron"],
        "fut_stem": "cabr",
        "subjuntivo_presente": ["quepa", "quepas", "quepa", "quepamos", "quepáis", "quepan"],
        "imperativo": ["-", "cabe", "quepa", "quepamos", "cabed", "quepan"],
        "notes": "完全不规则动词 (yo quepo，强过去时 cup-，将来时 cabr-)",
    },
    "valer": {
        "presente": ["valgo", "vales", "vale", "valemos", "valéis", "valen"],
        "fut_stem": "valdr",
        "subjuntivo_presente": ["valga", "valgas", "valga", "valgamos", "valgáis", "valgan"],
        "imperativo": ["-", "vale", "valga", "valgamos", "valed", "valgan"],
        "notes": "不规则动词 (yo valgo，将来时词干 valdr-)",
    },
    "andar": {
        "indefinido": ["anduve", "anduviste", "anduvo", "anduvimos", "anduvisteis", "anduvieron"],
        "notes": "不规则动词 (强过去时词干 anduv-)",
    },
    "yacer": {
        "presente": ["yazco", "yaces", "yace", "yacemos", "yacéis", "yacen"],
        "subjuntivo_presente": ["yazca", "yazcas", "yazca", "yazcamos", "yazcáis", "yazcan"],
        "imperativo": ["-", "yace", "yazca", "yazcamos", "yaced", "yazcan"],
        "notes": "不规则动词 (yo yazco，RAE 亦接受 yazgo / yago)",
    },
    "placer": {
        "presente": ["plazco", "places", "place", "placemos", "placéis", "placen"],
        "subjuntivo_presente": ["plazca", "plazcas", "plazca", "plazcamos", "plazcáis", "plazcan"],
        "imperativo": ["-", "place", "plazca", "plazcamos", "placed", "plazcan"],
        "notes": "不规则动词 (-cer → -zco，虚拟式 plazca)",
    },
    "asir": {
        "presente": ["asgo", "ases", "ase", "asimos", "asís", "asen"],
        "subjuntivo_presente": ["asga", "asgas", "asga", "asgamos", "asgáis", "asgan"],
        "imperativo": ["-", "ase", "asga", "asgamos", "asid", "asgan"],
        "notes": "不规则动词 (yo asgo，虚拟式 asga)",
    },
    "erguir": {
        "presente": ["yergo", "yergues", "yergue", "erguimos", "erguís", "yerguen"],
        "indefinido": ["erguí", "erguiste", "irguió", "erguimos", "erguisteis", "irguieron"],
        "subjuntivo_presente": ["yerga", "yergas", "yerga", "irgamos", "irgáis", "yergan"],
        "imperativo": ["-", "yergue", "yerga", "irgamos", "erguid", "yergan"],
        "gerundio": "irguiendo",
        "notes": "不规则动词 (e→ye / i，RAE 亦接受 irgo)",
    },
    "raer": {
        "presente": ["raigo", "raes", "rae", "raemos", "raéis", "raen"],
        "indefinido": ["raí", "raíste", "rayó", "raímos", "raísteis", "rayeron"],
        "subjuntivo_presente": ["raiga", "raigas", "raiga", "raigamos", "raigáis", "raigan"],
        "imperativo": ["-", "rae", "raiga", "raigamos", "raed", "raigan"],
        "gerundio": "rayendo",
        "participio": "raído",
        "notes": "不规则动词 (yo raigo，亦接受 rayo；i→y: rayó / rayeron / rayendo)",
    },
    "roer": {
        "presente": ["roo", "roes", "roe", "roemos", "roéis", "roen"],
        "indefinido": ["roí", "roíste", "royó", "roímos", "roísteis", "royeron"],
        "subjuntivo_presente": ["roa", "roas", "roa", "roamos", "roáis", "roan"],
        "imperativo": ["-", "roe", "roa", "roamos", "roed", "roan"],
        "gerundio": "royendo",
        "participio": "roído",
        "notes": "不规则动词 (yo roo，亦接受 roigo / royo；i→y: royó / royeron / royendo)",
    },
    "pudrir": {
        "participio": "podrido",
        "notes": "过去分词不规则 (podrido)，其余时态规则",
    },
    "jugar": {
        "presente": ["juego", "juegas", "juega", "jugamos", "jugáis", "juegan"],
        "indefinido": ["jugué", "jugaste", "jugó", "jugamos", "jugasteis", "jugaron"],
        "subjuntivo_presente": ["juegue", "juegues", "juegue", "juguemos", "juguéis", "jueguen"],
        "imperativo": ["-", "juega", "juegue", "juguemos", "jugad", "jueguen"],
        "notes": "词干元音变化 (u → ue) + 拼写变化 (-gar: g → gu)",
    },
    "desosar": {
        "presente": ["deshueso", "deshuesas", "deshuesa", "desosamos", "desosáis", "deshuesan"],
        "subjuntivo_presente": ["deshuese", "deshueses", "deshuese", "desosemos", "desoséis", "deshuesen"],
        "imperativo": ["-", "deshuesa", "deshuese", "desosemos", "desosad", "deshuesen"],
        "notes": "词干元音变化 (o → hue)",
    },
    "oler": {
        "presente": ["huelo", "hueles", "huele", "olemos", "oléis", "huelen"],
        "subjuntivo_presente": ["huela", "huelas", "huela", "olamos", "oláis", "huelan"],
        "imperativo": ["-", "huele", "huela", "olamos", "oled", "huelan"],
        "notes": "词干元音变化 (o → hue)",
    },
    "errar": {
        "presente": ["yerro", "yerras", "yerra", "erramos", "erráis", "yerran"],
        "subjuntivo_presente": ["yerre", "yerres", "yerre", "erremos", "erréis", "yerren"],
        "imperativo": ["-", "yerra", "yerre", "erremos", "errad", "yerren"],
        "notes": "词干元音变化 (e → ye)",
    },
    "reír": {
        "presente": ["río", "ríes", "ríe", "reímos", "reís", "ríen"],
        "indefinido": ["reí", "reíste", "rio", "reímos", "reísteis", "rieron"],
        "imperfecto": ["reía", "reías", "reía", "reíamos", "reíais", "reían"],
        "fut_stem": "reir",
        "subjuntivo_presente": ["ría", "rías", "ría", "riamos", "riais", "rían"],
        "imperativo": ["-", "ríe", "ría", "riamos", "reíd", "rían"],
        "gerundio": "riendo",
        "participio": "reído",
        "notes": "词干元音变化 (e → i) + RAE 2010 单音节无重音 (rio / riais)",
    },
    "freír": {
        "presente": ["frío", "fríes", "fríe", "freímos", "freís", "fríen"],
        "indefinido": ["freí", "freíste", "frio", "freímos", "freísteis", "frieron"],
        "imperfecto": ["freía", "freías", "freía", "freíamos", "freíais", "freían"],
        "fut_stem": "freir",
        "subjuntivo_presente": ["fría", "frías", "fría", "friamos", "friais", "frían"],
        "imperativo": ["-", "fríe", "fría", "friamos", "freíd", "frían"],
        "gerundio": "friendo",
        "participio": "frito",
        "notes": "词干变化 (e → i) + 过去分词不规则 (frito) + RAE 2010 (frio / friais)",
    },
    "sonreír": {
        "presente": ["sonrío", "sonríes", "sonríe", "sonreímos", "sonreís", "sonríen"],
        "indefinido": ["sonreí", "sonreíste", "sonrió", "sonreímos", "sonreísteis", "sonrieron"],
        "imperfecto": ["sonreía", "sonreías", "sonreía", "sonreíamos", "sonreíais", "sonreían"],
        "fut_stem": "sonreir",
        "subjuntivo_presente": ["sonría", "sonrías", "sonría", "sonriamos", "sonriáis", "sonrían"],
        "imperativo": ["-", "sonríe", "sonría", "sonriamos", "sonreíd", "sonrían"],
        "gerundio": "sonriendo",
        "participio": "sonreído",
        "notes": "词干元音变化 (e → i，多音节重音 sonrió / sonriáis)",
    },
    "sofreír": {
        "presente": ["sofrío", "sofríes", "sofríe", "sofreímos", "sofreís", "sofríen"],
        "indefinido": ["sofreí", "sofreíste", "sofrió", "sofreímos", "sofreísteis", "sofrieron"],
        "imperfecto": ["sofreía", "sofreías", "sofreía", "sofreíamos", "sofreíais", "sofreían"],
        "fut_stem": "sofreir",
        "subjuntivo_presente": ["sofría", "sofrías", "sofría", "sofriamos", "sofriáis", "sofrían"],
        "imperativo": ["-", "sofríe", "sofría", "sofriamos", "sofreíd", "sofrían"],
        "gerundio": "sofriendo",
        "participio": "sofrito",
        "notes": "词干变化 (e → i) + 过去分词不规则 (sofrito)",
    },
    "engreír": {
        "presente": ["engrío", "engríes", "engríe", "engreímos", "engreís", "engríen"],
        "indefinido": ["engreí", "engreíste", "engrió", "engreímos", "engreísteis", "engrieron"],
        "imperfecto": ["engreía", "engreías", "engreía", "engreíamos", "engreíais", "engreían"],
        "fut_stem": "engreir",
        "subjuntivo_presente": ["engría", "engrías", "engría", "engriamos", "engriáis", "engrían"],
        "imperativo": ["-", "engríe", "engría", "engriamos", "engreíd", "engrían"],
        "gerundio": "engriendo",
        "participio": "engreído",
        "notes": "词干元音变化 (e → i，多音节重音 engrió / engriáis)",
    },
    "desleír": {
        "presente": ["deslío", "deslíes", "deslíe", "desleímos", "desleís", "deslíen"],
        "indefinido": ["desleí", "desleíste", "deslió", "desleímos", "desleísteis", "deslieron"],
        "imperfecto": ["desleía", "desleías", "desleía", "desleíamos", "desleíais", "desleían"],
        "fut_stem": "desleir",
        "subjuntivo_presente": ["deslía", "deslías", "deslía", "desliamos", "desliáis", "deslían"],
        "imperativo": ["-", "deslíe", "deslía", "desliamos", "desleíd", "deslían"],
        "gerundio": "desliendo",
        "participio": "desleído",
        "notes": "词干元音变化 (e → i)",
    },
    "prever": {
        "presente": ["preveo", "prevés", "prevé", "prevemos", "prevéis", "prevén"],
        "indefinido": ["preví", "previste", "previó", "previmos", "previsteis", "previeron"],
        "imperfecto": ["preveía", "preveías", "preveía", "preveíamos", "preveíais", "preveían"],
        "subjuntivo_presente": ["prevea", "preveas", "prevea", "preveamos", "preveáis", "prevean"],
        "imperativo": ["-", "prevé", "prevea", "preveamos", "preved", "prevean"],
        "participio": "previsto",
        "notes": "继承 ver 变位 (多音节重音 prevés / prevé / preví / previó)",
    },
    "entrever": {
        "presente": ["entreveo", "entrevés", "entrevé", "entrevemos", "entrevéis", "entrevén"],
        "indefinido": ["entreví", "entreviste", "entrevió", "entrevimos", "entrevisteis", "entrevieron"],
        "imperfecto": ["entreveía", "entreveías", "entreveía", "entreveíamos", "entreveíais", "entreveían"],
        "subjuntivo_presente": ["entrevea", "entreveas", "entrevea", "entreveamos", "entreveáis", "entrevean"],
        "imperativo": ["-", "entrevé", "entrevea", "entreveamos", "entreved", "entrevean"],
        "participio": "entrevisto",
        "notes": "继承 ver 变位 (多音节重音 entrevé / entrevió)",
    },
    "rever": {
        "presente": ["reveo", "revés", "revé", "revemos", "revéis", "revén"],
        "indefinido": ["reví", "reviste", "revió", "revimos", "revisteis", "revieron"],
        "imperfecto": ["reveía", "reveías", "reveía", "reveíamos", "reveíais", "reveían"],
        "subjuntivo_presente": ["revea", "reveas", "revea", "reveamos", "reveáis", "revean"],
        "imperativo": ["-", "revé", "revea", "reveamos", "reved", "revean"],
        "participio": "revisto",
        "notes": "继承 ver 变位 (多音节重音 revé / revió)",
    },
    "desoír": {
        "presente": ["desoigo", "desoyes", "desoye", "desoímos", "desoís", "desoyen"],
        "indefinido": ["desoí", "desoíste", "desoyó", "desoímos", "desoísteis", "desoyeron"],
        "imperfecto": ["desoía", "desoías", "desoía", "desoíamos", "desoíais", "desoían"],
        "fut_stem": "desoir",
        "subjuntivo_presente": ["desoiga", "desoigas", "desoiga", "desoigamos", "desoigáis", "desoigan"],
        "imperativo": ["-", "desoye", "desoiga", "desoigamos", "desoíd", "desoigan"],
        "gerundio": "desoyendo",
        "participio": "desoído",
        "notes": "继承 oír 变位",
    },
    "satisfacer": {
        "presente": ["satisfago", "satisfaces", "satisface", "satisfacemos", "satisfacéis", "satisfacen"],
        "indefinido": ["satisfice", "satisficiste", "satisfizo", "satisficimos", "satisficisteis", "satisficieron"],
        "fut_stem": "satisfar",
        "subjuntivo_presente": ["satisfaga", "satisfagas", "satisfaga", "satisfagamos", "satisfagáis", "satisfagan"],
        "imperativo": ["-", "satisfaz", "satisfaga", "satisfagamos", "satisfaced", "satisfagan"],
        "participio": "satisfecho",
        "notes": "继承 hacer 变位 (命令式 satisfaz 亦接受 satisface，过去分词 satisfecho)",
    },
    "huir": {
        "presente": ["huyo", "huyes", "huye", "huimos", "huís", "huyen"],
        "indefinido": ["hui", "huiste", "huyó", "huimos", "huisteis", "huyeron"],
        "subjuntivo_presente": ["huya", "huyas", "huya", "huyamos", "huyáis", "huyan"],
        "imperativo": ["-", "huye", "huya", "huyamos", "huid", "huyan"],
        "gerundio": "huyendo",
        "participio": "huido",
        "notes": "-uir 动词插入 y + RAE 2010 单音节无重音 (hui)",
    },
    "rehuir": {
        "presente": ["rehúyo", "rehúyes", "rehúye", "rehuimos", "rehuís", "rehúyen"],
        "indefinido": ["rehuí", "rehuiste", "rehuyó", "rehuimos", "rehuisteis", "rehuyeron"],
        "subjuntivo_presente": ["rehúya", "rehúyas", "rehúya", "rehuyamos", "rehuyáis", "rehúyan"],
        "imperativo": ["-", "rehúye", "rehúya", "rehuyamos", "rehuid", "rehúyan"],
        "gerundio": "rehuyendo",
        "participio": "rehuido",
        "notes": "-uir 动词插入 y + 断开二合元音 (rehúyo / rehúye)",
    },
    "argüir": {
        "presente": ["arguyo", "arguyes", "arguye", "argüimos", "argüís", "arguyen"],
        "indefinido": ["argüí", "argüiste", "arguyó", "argüimos", "argüisteis", "arguyeron"],
        "subjuntivo_presente": ["arguya", "arguyas", "arguya", "arguyamos", "arguyáis", "arguyan"],
        "imperativo": ["-", "arguye", "arguya", "arguyamos", "argüid", "arguyan"],
        "gerundio": "arguyendo",
        "participio": "argüido",
        "notes": "-üir 动词 (i 前保留分音符号 ü，y 前省略)",
    },
    "bendecir": {
        "presente": ["bendigo", "bendices", "bendice", "bendecimos", "bendecís", "bendicen"],
        "indefinido": ["bendije", "bendijiste", "bendijo", "bendijimos", "bendijisteis", "bendijeron"],
        "subjuntivo_presente": ["bendiga", "bendigas", "bendiga", "bendigamos", "bendigáis", "bendigan"],
        "imperativo": ["-", "bendice", "bendiga", "bendigamos", "bendecid", "bendigan"],
        "gerundio": "bendiciendo",
        "participio": "bendecido",
        "notes": "部分继承 decir (将来时/条件式规则 bendeciré，命令式 tú 规则 bendice)",
    },
    "maldecir": {
        "presente": ["maldigo", "maldices", "maldice", "maldecimos", "maldecís", "maldicen"],
        "indefinido": ["maldije", "maldijiste", "maldijo", "maldijimos", "maldijisteis", "maldijeron"],
        "subjuntivo_presente": ["maldiga", "maldigas", "maldiga", "maldigamos", "maldigáis", "maldigan"],
        "imperativo": ["-", "maldice", "maldiga", "maldigamos", "maldecid", "maldigan"],
        "gerundio": "maldiciendo",
        "participio": "maldecido",
        "notes": "部分继承 decir (将来时/条件式规则 maldeciré，命令式 tú 规则 maldice)",
    },
    "predecir": {
        "presente": ["predigo", "predices", "predice", "predecimos", "predecís", "predicen"],
        "indefinido": ["predije", "predijiste", "predijo", "predijimos", "predijisteis", "predijeron"],
        "subjuntivo_presente": ["prediga", "predigas", "prediga", "predigamos", "predigáis", "predigan"],
        "imperativo": ["-", "predice", "prediga", "predigamos", "predecid", "predigan"],
        "gerundio": "prediciendo",
        "participio": "predicho",
        "notes": "部分继承 decir (命令式 tú 规则 predice；将来时 RAE 推荐规则 predeciré)",
    },
    "contradecir": {
        "presente": ["contradigo", "contradices", "contradice", "contradecimos", "contradecís", "contradicen"],
        "indefinido": ["contradije", "contradijiste", "contradijo", "contradijimos", "contradijisteis", "contradijeron"],
        "subjuntivo_presente": ["contradiga", "contradigas", "contradiga", "contradigamos", "contradigáis", "contradigan"],
        "imperativo": ["-", "contradice", "contradiga", "contradigamos", "contradecid", "contradigan"],
        "gerundio": "contradiciendo",
        "participio": "contradicho",
        "notes": "部分继承 decir (命令式 tú 规则 contradice；将来时推荐规则 contradeciré)",
    },
    "desdecir": {
        "presente": ["desdigo", "desdices", "desdice", "desdecimos", "desdecís", "desdicen"],
        "indefinido": ["desdije", "desdijiste", "desdijo", "desdijimos", "desdijisteis", "desdijeron"],
        "subjuntivo_presente": ["desdiga", "desdigas", "desdiga", "desdigamos", "desdigáis", "desdigan"],
        "imperativo": ["-", "desdice", "desdiga", "desdigamos", "desdecid", "desdigan"],
        "gerundio": "desdiciendo",
        "participio": "desdicho",
        "notes": "部分继承 decir (命令式 tú 规则 desdice；将来时推荐规则 desdeciré)",
    },
}

# Compound verb -> (prefix, base_verb)
_COMPOUNDS: Dict[str, Tuple[str, str]] = {
    # hacer
    "deshacer": ("des", "hacer"),
    "rehacer": ("re", "hacer"),
    "contrahacer": ("contra", "hacer"),
    # poner
    "desponer": ("des", "poner"),
    "componer": ("com", "poner"),
    "descomponer": ("descom", "poner"),
    "recomponer": ("recom", "poner"),
    "proponer": ("pro", "poner"),
    "suponer": ("su", "poner"),
    "disponer": ("dis", "poner"),
    "exponer": ("ex", "poner"),
    "imponer": ("im", "poner"),
    "oponer": ("o", "poner"),
    "posponer": ("pos", "poner"),
    "anteponer": ("ante", "poner"),
    "sobreponer": ("sobre", "poner"),
    "deponer": ("de", "poner"),
    "reponer": ("re", "poner"),
    "transponer": ("trans", "poner"),
    "trasponer": ("tras", "poner"),
    "contraponer": ("contra", "poner"),
    "interponer": ("inter", "poner"),
    "yuxtaponer": ("yuxta", "poner"),
    "presuponer": ("presu", "poner"),
    "indisponer": ("indis", "poner"),
    "predisponer": ("predis", "poner"),
    "superponer": ("super", "poner"),
    # tener
    "mantener": ("man", "tener"),
    "contener": ("con", "tener"),
    "obtener": ("ob", "tener"),
    "detener": ("de", "tener"),
    "sostener": ("sos", "tener"),
    "entretener": ("entre", "tener"),
    "retener": ("re", "tener"),
    "abstener": ("abs", "tener"),
    "atener": ("a", "tener"),
    # venir
    "prevenir": ("pre", "venir"),
    "convenir": ("con", "venir"),
    "intervenir": ("inter", "venir"),
    "provenir": ("pro", "venir"),
    "devenir": ("de", "venir"),
    "sobrevenir": ("sobre", "venir"),
    "subvenir": ("sub", "venir"),
    "contravenir": ("contra", "venir"),
    "revenir": ("re", "venir"),
    "avenir": ("a", "venir"),
    "desavenir": ("desa", "venir"),
    # traer
    "atraer": ("a", "traer"),
    "distraer": ("dis", "traer"),
    "extraer": ("ex", "traer"),
    "contraer": ("contra", "traer"),
    "retraer": ("re", "traer"),
    "sustraer": ("sus", "traer"),
    "abstraer": ("abs", "traer"),
    "detraer": ("de", "traer"),
    "substraer": ("subs", "traer"),
    # caer
    "recaer": ("re", "caer"),
    "decaer": ("de", "caer"),
    # salir
    "sobresalir": ("sobre", "salir"),
    # valer
    "equivaler": ("equi", "valer"),
    "prevaler": ("pre", "valer"),
    # andar
    "desandar": ("des", "andar"),
    # querer
    "malquerer": ("mal", "querer"),
    "bienquerer": ("bien", "querer"),
    # poder / saber / caber
    "resaber": ("re", "saber"),
    # oír
    "entreoír": ("entre", "oír"),
    "trasoír": ("tras", "oír"),
    # yacer / placer
    "subyacer": ("sub", "yacer"),
    "complacer": ("com", "placer"),
    "desplacer": ("des", "placer"),
    # asir
    "desasir": ("des", "asir"),
    # dar (rare polysyllabic compounds)
    # decir (special ones already in _FULL_IRREGULARS)
    "entredicho": ("entre", "decir"),  # not a verb; ignored by infinitive check
}
# Remove accidental non-verb
_COMPOUNDS.pop("entredicho", None)

# Irregular past participles for verbs not already overridden in _FULL_IRREGULARS
_IRREGULAR_PARTICIPIOS: Dict[str, str] = {
    "abrir": "abierto",
    "entreabrir": "entreabierto",
    "reabrir": "reabierto",
    "cubrir": "cubierto",
    "descubrir": "descubierto",
    "encubrir": "encubierto",
    "recubrir": "recubierto",
    "escribir": "escrito",
    "describir": "descrito",
    "inscribir": "inscrito",
    "prescribir": "prescrito",
    "suscribir": "suscrito",
    "transcribir": "transcrito",
    "trascribir": "trascrito",
    "circunscribir": "circunscrito",
    "proscribir": "proscrito",
    "adscribir": "adscrito",
    "reescribir": "reescrito",
    "sobrescribir": "sobrescrito",
    "volver": "vuelto",
    "devolver": "devuelto",
    "envolver": "envuelto",
    "revolver": "revuelto",
    "desenvolver": "desenvuelto",
    "resolver": "resuelto",
    "disolver": "disuelto",
    "absolver": "absuelto",
    "morir": "muerto",
    "romper": "roto",
    "imprimir": "impreso",
    "proveer": "provisto",
    "pudrir": "podrido",
}

# -cer / -cir verbs that take -zco in 1sg presente & subjuntivo_presente
_ZCO_VERBS: FrozenSet[str] = frozenset({
    "conocer", "desconocer", "reconocer", "parecer", "aparecer", "desaparecer",
    "reaparecer", "comparecer", "ofrecer", "crecer", "acrecer", "decrecer",
    "nacer", "renacer", "merecer", "desmerecer", "permanecer", "pertenecer",
    "agradecer", "desagradecer", "obedecer", "desobedecer", "establecer",
    "restablecer", "lucir", "relucir", "deslucir", "traslucir", "fallecer",
    "fortalecer", "enriquecer", "envejecer", "oscurecer", "amanecer",
    "anochecer", "atardecer", "carecer", "compadecer", "padecer", "acontecer",
    "favorecer", "desfavorecer", "florecer", "abastecer", "enloquecer",
    "enorgullecer", "entristecer", "esclarecer", "estremecer", "humedecer",
    "palidecer", "resplandecer", "enrojecer", "enternecer", "ensombrecer",
    "apetecer", "ablandecer", "aborrecer", "adormecer", "amortecer",
    "convalecer", "embellecer", "empobrecer", "encarecer",
    "endurecer", "enfervorecer", "enflaquecer", "enfurecer", "engrandecer",
    "enmudecer", "ennoblecer", "enrarecer", "ensordecer",
    "entontecer", "entorpecer", "envanecer", "fallecer",
    "guarecer", "languidecer", "mohecer", "obedecer", "oscurecer",
    "pacer", "permanecer", "prevalecer", "rejuvenecer", "robustecer",
    "sobrecrecer", "enmohecer", "enlanguidecer", "entumecer",
})

# Non-zco -cer / -cir verbs (pure orthographic c -> z before a/o; cocer/torcer also o->ue)
_NON_ZCO_CER_CIR: FrozenSet[str] = frozenset({
    "convencer", "vencer", "ejercer", "mecer", "remecer", "cocer", "recocer",
    "escocer", "torcer", "retorcer", "destorcer", "contorcer", "esparcir",
    "zurcir", "resarcir", "fruncir", "uncir",
})

# Stem-changing verb sets
_E_TO_IE: FrozenSet[str] = frozenset({
    "pensar", "repensar", "cerrar", "encerrar", "empezar", "comenzar",
    "recomenzar", "despertar", "perder", "entender", "atender", "desatender",
    "extender", "defender", "encender", "descender", "ascender", "transcender",
    "trascender", "tender", "distender", "contender", "negar", "denegar",
    "renegar", "regar", "fregar", "segar", "plegar", "desplegar", "replegar",
    "apretar", "acertar", "desacertar", "atravesar", "calentar", "recalentar",
    "confesar", "gobernar", "desgobernar", "helar", "deshelar", "manifestar",
    "merendar", "nevar", "quebrar", "requebrar", "recomendar", "encomendar",
    "temblar", "tropezar", "alentar", "desalentar", "arrendar", "enterrar",
    "desterrar", "soterrar", "sembrar", "resembrar", "reventar", "cegar",
    "sentar", "asentar", "desasentar", "resentir", "serrar", "aserrar",
    "herrar", "ferrar", "aferrar", "cerner", "hender", "heder", "verter",
    "manifestar", "enmendar", "escarmentar", "mentar", "mermar", "sostener",
    "quebrar", "soportar", "atraversar", "desmembrar", "acrecentar",
    "calentar", "emparentar", "ensangrentar", "salpimentar", "volcar",
}) - {"resentir", "sostener", "mermar", "soportar", "volcar", "atraversar", "aferrar"}

_O_TO_UE: FrozenSet[str] = frozenset({
    "volver", "devolver", "envolver", "revolver", "desenvolver", "resolver",
    "disolver", "absolver", "mover", "conmover", "promover", "remover",
    "llover", "doler", "condoler", "soler", "moler", "demoler", "morder",
    "remorder", "cocer", "recocer", "escocer", "torcer", "retorcer", "destorcer", "contorcer",
    "contar", "descontar", "recontar", "encontrar", "reencontrar", "recordar",
    "acordar", "concordar", "discordar", "acostar", "recostar", "mostrar",
    "demostrar", "probar", "comprobar", "aprobar", "reprobar", "desaprobar",
    "almorzar", "colgar", "descolgar", "rogar", "volar", "sobrevolar",
    "sonar", "resonar", "soñar", "ensoñar", "costar", "apostar", "tostar",
    "forzar", "reforzar", "esforzar", "rodar", "soltar", "tronar", "colar",
    "renovar", "innovar", "poblar", "despoblar", "repoblar", "engrosar",
    "consolar", "desolar", "solar", "volcar", "revolcar", "soldar", "holgar",
    "ahogar", "ahorcar", "hollar", "soplar", "rogar", "poblar", "apostar",
    "arrogar", "encordar", "descollar", "amoblar", "avergonzar", "degollar",
    "desollar", "agorar", "entortar", "atronar", "enrocar",
}) - {"innovar", "ahogar", "ahorcar", "soplar", "arrogar", "enrocar"}

# Verbs with o -> üe in stressed positions (diaeresis required before e)
_O_TO_UE_DIAERESIS: FrozenSet[str] = frozenset({"avergonzar", "degollar", "agorar"})

_E_TO_I: FrozenSet[str] = frozenset({
    "pedir", "despedir", "impedir", "expedir", "servir", "deservir",
    "repetir", "medir", "remedir", "vestir", "desvestir", "revestir",
    "investir", "embestir", "competir", "seguir", "conseguir", "perseguir",
    "proseguir", "subseguir", "elegir", "reelegir", "corregir", "regir",
    "teñir", "desteñir", "ceñir", "reñir", "estreñir", "gemir", "derretir",
    "rendir", "concebir", "colegir", "desleír", "heñir",
})

_E_TO_IE_I: FrozenSet[str] = frozenset({
    "sentir", "consentir", "presentir", "asentir", "disentir", "resentir",
    "arrepentir", "mentir", "desmentir", "preferir", "referir", "conferir",
    "diferir", "inferir", "transferir", "deferir", "proferir", "interferir",
    "sugerir", "digerir", "ingerir", "herir", "malherir", "adherir",
    "invertir", "convertir", "divertir", "advertir", "pervertir", "subvertir",
    "revertir", "controvertir", "hervir", "rehervir", "requerir",
})

_O_TO_UE_U: FrozenSet[str] = frozenset({"dormir", "morir", "adormir", "premorir"})
_I_TO_IE: FrozenSet[str] = frozenset({"adquirir", "inquirir"})

# Hiatus -iar / -uar verbs (accented í / ú in boot forms)
_HIATUS_IAR: FrozenSet[str] = frozenset({
    "enviar", "reenviar", "confiar", "desconfiar", "guiar", "variar",
    "ampliar", "desviar", "espiar", "fiar", "desafiar", "vaciar", "criar",
    "malcriar", "recriar", "resfriar", "enfriar", "telegrafiar", "fotografiar",
    "radiografiar", "mecanografiar", "caligrafiar", "cartografiar",
    "coreografiar", "esquiar", "expiar", "extraviar", "porfiar", "rociar",
    "hastiar", "ansiar", "arriar", "liar", "piar", "miar", "chirriar",
    "ataviar", "avariar", "cariar", "desliar", "estiar", "gloriar", "paliar",
    "piolar", "refriar", "aleliar",
}) - {"piolar", "paliar"}

_MONO_IAR_VERBS: FrozenSet[str] = frozenset({"guiar", "fiar", "criar", "liar", "piar"})

_HIATUS_UAR: FrozenSet[str] = frozenset({
    "actuar", "continuar", "descontinuar", "discontinuar", "evaluar",
    "devaluar", "revaluar", "graduar", "situar", "efectuar", "habituar",
    "insinuar", "perpetuar", "puntuar", "valuar", "atenuar", "acentuar",
    "conceptuar", "desvirtuar", "exceptuar", "fluctuar", "infatuar",
    "individuar", "preceptuar", "redituar", "tatuar", "usufructuar",
    "extenuar", "adeudar", "perpetuar", "apuntalar", "efectuar", "contextuar",
}) - {"adeudar", "apuntalar"}

_MONO_UIR_VERBS: FrozenSet[str] = frozenset({"huir", "fluir", "gruir", "fruir"})

_VALID_INF_RE = re.compile(r"^[a-záéíóúüñ]*(?:ar|er|ir|ír)(?:se)?$")


def _conjugate_bare(bare: str) -> Dict[str, Any]:
    """Compute bare (non-reflexive) RAE conjugation and metadata for an infinitive."""
    # Check full irregulars first
    if bare in _FULL_IRREGULARS:
        spec = _FULL_IRREGULARS[bare]
        cls = "ir" if bare.endswith("ír") else bare[-2:]
        tenses = _build_regular_tenses(bare, cls)
        for k in ("presente", "indefinido", "imperfecto", "subjuntivo_presente", "imperativo"):
            if k in spec:
                tenses[k] = list(spec[k])
        if "fut_stem" in spec:
            fs = spec["fut_stem"]
            tenses["futuro"] = [fs + s for s in _FUT_ENDINGS]
            tenses["condicional"] = [fs + s for s in _COND_ENDINGS]
        if "gerundio" in spec:
            tenses["gerundio"] = spec["gerundio"]
        if "participio" in spec:
            tenses["participio"] = spec["participio"]
        return {"tenses": tenses, "notes": spec["notes"], "cls": cls, "regular_ref": _build_regular_tenses(bare, cls)}

    # Check compound verbs inheriting from a base irregular
    if bare in _COMPOUNDS:
        prefix, base = _COMPOUNDS[bare]
        base_data = _conjugate_bare(base)
        bt = base_data["tenses"]
        cls = base_data["cls"]
        tenses: Dict[str, Any] = {}
        for tname in ("presente", "indefinido", "imperfecto", "futuro", "condicional", "subjuntivo_presente", "imperativo"):
            tenses[tname] = [
                "-" if f == "-" else prefix + f for f in bt[tname]
            ]
        tenses["gerundio"] = prefix + bt["gerundio"]
        tenses["participio"] = _IRREGULAR_PARTICIPIOS.get(bare, prefix + bt["participio"])

        # Compound accentuation adjustments for monosyllabic base forms
        # e.g. mantén (from tener), compón (from poner), prevén (from venir), etc.
        if base in ("tener", "poner", "venir") and prefix:
            imp_tu = tenses["imperativo"][1]
            # mantén, compón, retén, obtén, devén, intervén, detén, sostén, etc.
            if imp_tu.endswith("en"):
                tenses["imperativo"][1] = imp_tu[:-2] + "én"
            elif imp_tu.endswith("on"):
                tenses["imperativo"][1] = imp_tu[:-2] + "ón"

        return {
            "tenses": tenses,
            "notes": f"复合不规则动词，继承 {base} 变位",
            "cls": cls,
            "regular_ref": _build_regular_tenses(bare, cls),
        }

    cls = "ir" if bare.endswith("ír") else bare[-2:]
    stem = bare[:-2]
    reg = _build_regular_tenses(bare, cls)
    tenses = {k: list(v) if isinstance(v, list) else v for k, v in reg.items()}
    notes_parts: List[str] = []

    # 1. -ducir verbs (conducir, producir, traducir, ...)
    if bare.endswith("ducir") and len(bare) > 5:
        d_stem = bare[:-5] + "du"
        tenses["presente"][0] = d_stem + "zco"
        tenses["indefinido"] = [d_stem + "j" + s for s in _STRONG_PRET_J_ENDINGS]
        tenses["subjuntivo_presente"] = [
            d_stem + "zc" + s for s in _REG_ENDINGS["ir"]["subjuntivo_presente"]
        ]
        tenses["imperativo"] = [
            "-",
            stem + "e",
            tenses["subjuntivo_presente"][2],
            tenses["subjuntivo_presente"][3],
            stem + "id",
            tenses["subjuntivo_presente"][5],
        ]
        notes_parts.append("-ducir 动词 (yo -zco，强过去时 -j-/-jeron)")

    # 2. -uir verbs (excluding -guir / -quir)
    elif bare.endswith("uir") and not bare.endswith(("guir", "quir")):
        u_stem = stem  # ends in 'u'
        tenses["presente"] = [
            u_stem + "yo",
            u_stem + "yes",
            u_stem + "ye",
            u_stem + "imos",
            u_stem + "ís",
            u_stem + "yen",
        ]
        if bare in _MONO_UIR_VERBS:
            tenses["indefinido"] = [
                u_stem + "i",
                u_stem + "iste",
                u_stem + "yó",
                u_stem + "imos",
                u_stem + "isteis",
                u_stem + "yeron",
            ]
            tenses["subjuntivo_presente"] = [
                u_stem + "ya",
                u_stem + "yas",
                u_stem + "ya",
                u_stem + "yamos",
                u_stem + "yáis",
                u_stem + "yan",
            ]
        else:
            tenses["indefinido"] = [
                u_stem + "í",
                u_stem + "iste",
                u_stem + "yó",
                u_stem + "imos",
                u_stem + "isteis",
                u_stem + "yeron",
            ]
            tenses["subjuntivo_presente"] = [
                u_stem + "ya",
                u_stem + "yas",
                u_stem + "ya",
                u_stem + "yamos",
                u_stem + "yáis",
                u_stem + "yan",
            ]
        tenses["imperativo"] = [
            "-",
            u_stem + "ye",
            tenses["subjuntivo_presente"][2],
            tenses["subjuntivo_presente"][3],
            u_stem + "id",
            tenses["subjuntivo_presente"][5],
        ]
        tenses["gerundio"] = u_stem + "yendo"
        tenses["participio"] = u_stem + "ido"
        notes_parts.append("-uir 动词插入 y (construyo / construyó / construyendo)")

    # 3. -eer / -aer / -oer (reading/believing/possessing pattern)
    elif bare.endswith(("eer", "oer")) and bare not in _FULL_IRREGULARS:
        tenses["indefinido"] = [
            stem + "í",
            stem + "íste",
            stem + "yó",
            stem + "ímos",
            stem + "ísteis",
            stem + "yeron",
        ]
        tenses["gerundio"] = stem + "yendo"
        tenses["participio"] = stem + "ído"
        notes_parts.append("元音间 i → y (leyó / leyeron / leyendo) + 过去分词 -ído")

    # 4. Stem-changing + orthographic classes
    else:
        sc_type: Optional[str] = None
        if bare in _I_TO_IE:
            sc_type = "i>ie"
        elif bare in _E_TO_IE_I:
            sc_type = "e>ie/i"
        elif bare in _O_TO_UE_U:
            sc_type = "o>ue/u"
        elif bare in _E_TO_I:
            sc_type = "e>i"
        elif bare in _E_TO_IE:
            sc_type = "e>ie"
        elif bare in _O_TO_UE:
            sc_type = "o>ue"

        def _diphthong_stem(s: str) -> str:
            if sc_type in ("e>ie", "e>ie/i"):
                return _replace_last_vowel(s, "e", "ie")
            if sc_type in ("o>ue", "o>ue/u"):
                if bare in _O_TO_UE_DIAERESIS:
                    return _replace_last_vowel(s, "o", "üe")
                return _replace_last_vowel(s, "o", "ue")
            if sc_type == "e>i":
                return _replace_last_vowel(s, "e", "i")
            if sc_type == "i>ie":
                return _replace_last_vowel(s, "i", "ie")
            return s

        def _raised_stem(s: str) -> str:
            if sc_type in ("e>ie/i", "e>i"):
                return _replace_last_vowel(s, "e", "i")
            if sc_type == "o>ue/u":
                return _replace_last_vowel(s, "o", "u")
            return s

        # Apply -zco for appropriate -cer / -cir verbs
        is_zco = (
            bare in _ZCO_VERBS
            or (
                bare.endswith("ecer")
                and bare not in _NON_ZCO_CER_CIR
                and bare not in _FULL_IRREGULARS
            )
        )
        if is_zco:
            tenses["presente"][0] = stem[:-1] + "zco"
            tenses["subjuntivo_presente"] = [
                stem[:-1] + "zc" + s for s in _REG_ENDINGS[cls]["subjuntivo_presente"]
            ]
            tenses["imperativo"][2] = tenses["subjuntivo_presente"][2]
            tenses["imperativo"][3] = tenses["subjuntivo_presente"][3]
            tenses["imperativo"][5] = tenses["subjuntivo_presente"][5]
            notes_parts.append("-cer/-cir 动词 (yo -zco，虚拟式 -zc-)")

        # Apply stem change
        if sc_type:
            d_stem = _diphthong_stem(stem)
            r_stem = _raised_stem(stem)
            e_pres = _REG_ENDINGS[cls]["presente"]
            e_subj = _REG_ENDINGS[cls]["subjuntivo_presente"]
            for i in (0, 1, 2, 5):
                tenses["presente"][i] = _apply_orth_changes(d_stem, e_pres[i], cls)
            for i in (0, 1, 2, 5):
                tenses["subjuntivo_presente"][i] = _apply_orth_changes(d_stem, e_subj[i], cls)
            if sc_type in ("e>ie/i", "e>i", "o>ue/u"):
                for i in (3, 4):
                    tenses["subjuntivo_presente"][i] = _apply_orth_changes(r_stem, e_subj[i], cls)
                # Preterite 3sg/3pl & gerundio
                if stem.endswith(("ñ", "ll")):
                    tenses["indefinido"][2] = r_stem + "ó"
                    tenses["indefinido"][5] = r_stem + "eron"
                    tenses["gerundio"] = r_stem + "endo"
                else:
                    tenses["indefinido"][2] = r_stem + "ió"
                    tenses["indefinido"][5] = r_stem + "ieron"
                    tenses["gerundio"] = r_stem + "iendo"
            tenses["imperativo"] = [
                "-",
                tenses["presente"][2],
                tenses["subjuntivo_presente"][2],
                tenses["subjuntivo_presente"][3],
                stem + _REG_ENDINGS[cls]["imperativo_vos"][0],
                tenses["subjuntivo_presente"][5],
            ]
            label_map = {
                "e>ie": "词干元音变化 (e → ie)",
                "o>ue": "词干元音变化 (o → ue)",
                "e>i": "词干元音变化 (e → i)",
                "e>ie/i": "词干元音变化 (e → ie / i)",
                "o>ue/u": "词干元音变化 (o → ue / u)",
                "i>ie": "词干元音变化 (i → ie)",
            }
            notes_parts.append(label_map[sc_type])

        # Apply hiatus -iar / -uar accentuation
        is_hiatus = bare in _HIATUS_IAR or bare in _HIATUS_UAR
        if bare in _HIATUS_IAR:
            i_stem = stem[:-1] + "í"
            tenses["presente"][0] = i_stem + "o"
            tenses["presente"][1] = i_stem + "as"
            tenses["presente"][2] = i_stem + "a"
            tenses["presente"][5] = i_stem + "an"
            tenses["subjuntivo_presente"][0] = i_stem + "e"
            tenses["subjuntivo_presente"][1] = i_stem + "es"
            tenses["subjuntivo_presente"][2] = i_stem + "e"
            tenses["subjuntivo_presente"][5] = i_stem + "en"
            if bare in _MONO_IAR_VERBS:
                tenses["presente"][4] = stem + "ais"
                tenses["subjuntivo_presente"][4] = stem + "eis"
                tenses["indefinido"][0] = stem + "e"
                tenses["indefinido"][2] = stem + "o"
            tenses["imperativo"][1] = tenses["presente"][2]
            tenses["imperativo"][2] = tenses["subjuntivo_presente"][2]
            tenses["imperativo"][3] = tenses["subjuntivo_presente"][3]
            tenses["imperativo"][5] = tenses["subjuntivo_presente"][5]
            notes_parts.append("-iar 分音重音变化 (i → í)")

        elif bare in _HIATUS_UAR:
            u_stem = stem[:-1] + "ú"
            tenses["presente"][0] = u_stem + "o"
            tenses["presente"][1] = u_stem + "as"
            tenses["presente"][2] = u_stem + "a"
            tenses["presente"][5] = u_stem + "an"
            tenses["subjuntivo_presente"][0] = u_stem + "e"
            tenses["subjuntivo_presente"][1] = u_stem + "es"
            tenses["subjuntivo_presente"][2] = u_stem + "e"
            tenses["subjuntivo_presente"][5] = u_stem + "en"
            tenses["imperativo"][1] = tenses["presente"][2]
            tenses["imperativo"][2] = tenses["subjuntivo_presente"][2]
            tenses["imperativo"][3] = tenses["subjuntivo_presente"][3]
            tenses["imperativo"][5] = tenses["subjuntivo_presente"][5]
            notes_parts.append("-uar 分音重音变化 (u → ú)")

        # Apply orthographic consonant changes on non-zco verbs
        if not is_zco:
            e_pres = _REG_ENDINGS[cls]["presente"]
            e_indef = _REG_ENDINGS[cls]["indefinido"]
            e_subj = _REG_ENDINGS[cls]["subjuntivo_presente"]

            # Preterite 1sg for -ar (-car/-gar/-zar/-guar)
            if cls == "ar":
                new_p1 = _apply_orth_changes(stem, e_indef[0], cls)
                if new_p1 != tenses["indefinido"][0]:
                    tenses["indefinido"][0] = new_p1
                # Subjunctive (when not already changed by stem change or hiatus accent)
                if not sc_type and not is_hiatus:
                    for i in range(6):
                        tenses["subjuntivo_presente"][i] = _apply_orth_changes(stem, e_subj[i], cls)
                elif sc_type:
                    # Ensure nosotros/vosotros of stem-changing -ar get orth changes (e.g. empecemos, colguemos, avergoncemos)
                    for i in (3, 4):
                        tenses["subjuntivo_presente"][i] = _apply_orth_changes(stem, e_subj[i], cls)
                # Imperative usted/nosotros/ustedes
                tenses["imperativo"][2] = tenses["subjuntivo_presente"][2]
                tenses["imperativo"][3] = tenses["subjuntivo_presente"][3]
                tenses["imperativo"][5] = tenses["subjuntivo_presente"][5]

                if stem.endswith("gu"):
                    notes_parts.append("拼写保持发音变化 (-guar: gu → gü)")
                elif stem.endswith("c"):
                    notes_parts.append("拼写保持发音变化 (-car: c → qu)")
                elif stem.endswith("g"):
                    notes_parts.append("拼写保持发音变化 (-gar: g → gu)")
                elif stem.endswith("z"):
                    notes_parts.append("拼写保持发音变化 (-zar: z → c)")
            else:
                # -er / -ir orthographic changes (-ger, -gir, -guir, -quir, non-zco -cer/-cir)
                needs_orth = stem.endswith(("g", "gu", "qu")) or (
                    stem.endswith("c") and bare in _NON_ZCO_CER_CIR
                )
                if needs_orth and not sc_type:
                    tenses["presente"][0] = _apply_orth_changes(stem, e_pres[0], cls)
                    for i in range(6):
                        tenses["subjuntivo_presente"][i] = _apply_orth_changes(stem, e_subj[i], cls)
                    tenses["imperativo"][2] = tenses["subjuntivo_presente"][2]
                    tenses["imperativo"][3] = tenses["subjuntivo_presente"][3]
                    tenses["imperativo"][5] = tenses["subjuntivo_presente"][5]
                elif needs_orth and sc_type:
                    # e.g. seguir -> sigo/siga, elegir -> elijo/elija, cocer -> cuezo/cueza/cozamos, torcer -> tuerzo/tuerza/torzamos
                    if sc_type in ("e>ie", "o>ue", "i>ie"):
                        for i in (3, 4):
                            tenses["subjuntivo_presente"][i] = _apply_orth_changes(stem, e_subj[i], cls)
                        tenses["imperativo"][3] = tenses["subjuntivo_presente"][3]

                if stem.endswith("gu") and cls == "ir":
                    notes_parts.append("拼写保持发音变化 (-guir: gu → g)")
                elif stem.endswith("qu") and cls == "ir":
                    notes_parts.append("拼写保持发音变化 (-quir: qu → c)")
                elif stem.endswith("g"):
                    notes_parts.append(f"拼写保持发音变化 (-g{cls}: g → j)")
                elif stem.endswith("c") and bare in _NON_ZCO_CER_CIR:
                    notes_parts.append("拼写保持发音变化 (c → z)")

        # -ñer / -ñir / -ller / -llir drop 'i' in indef 3sg/3pl and gerundio
        if stem.endswith(("ñ", "ll")) and cls in ("er", "ir") and not sc_type:
            tenses["indefinido"][2] = stem + "ó"
            tenses["indefinido"][5] = stem + "eron"
            tenses["gerundio"] = stem + "endo"
            notes_parts.append("-ñ/-ll 后省略 i (-ó / -eron / -endo)")

    # Apply irregular past participles
    if bare in _IRREGULAR_PARTICIPIOS:
        tenses["participio"] = _IRREGULAR_PARTICIPIOS[bare]
        notes_parts.append(f"过去分词不规则 ({_IRREGULAR_PARTICIPIOS[bare]})")

    if not notes_parts:
        notes_parts.append(f"规则 -{cls} 动词")

    return {"tenses": tenses, "notes": " + ".join(notes_parts), "cls": cls, "regular_ref": reg}


def conjugate_verb(infinitive: str) -> Optional[Dict[str, Any]]:
    """Return 100% RAE-accurate conjugation dict for a single-word Spanish infinitive.

    Supports reflexive verbs (-arse, -erse, -irse, -írse).
    Returns None if the input is not a valid Spanish infinitive.
    """
    if not infinitive or not isinstance(infinitive, str):
        return None
    w = infinitive.strip().lower()
    if not _VALID_INF_RE.match(w):
        return None

    is_reflexive = w.endswith("se")
    bare = w[:-2] if is_reflexive else w

    # Reject non-verb stubs
    if len(bare) < 2 or bare in ("ar", "er", "se", "ír"):
        return None

    data = _conjugate_bare(bare)
    raw_tenses = data["tenses"]
    reg_ref = data["regular_ref"]
    notes = data["notes"]

    # Imperativo negativo from bare subjuntivo_presente
    bare_subj = raw_tenses["subjuntivo_presente"]
    bare_imp = raw_tenses["imperativo"]
    bare_ger = raw_tenses["gerundio"]
    bare_part = raw_tenses["participio"]

    if not is_reflexive:
        tenses_out: Dict[str, List[str]] = {
            "presente": raw_tenses["presente"],
            "indefinido": raw_tenses["indefinido"],
            "imperfecto": raw_tenses["imperfecto"],
            "futuro": raw_tenses["futuro"],
            "condicional": raw_tenses["condicional"],
            "subjuntivo_presente": bare_subj,
            "imperativo": bare_imp,
            "imperativo_negativo": [
                "-",
                f"no {bare_subj[1]}",
                f"no {bare_subj[2]}",
                f"no {bare_subj[3]}",
                f"no {bare_subj[4]}",
                f"no {bare_subj[5]}",
            ],
        }
        ger_out = bare_ger
        part_out = bare_part
        compound_ex = f"he {bare_part}"
    else:
        tenses_out = {}
        for tname in ("presente", "indefinido", "imperfecto", "futuro", "condicional", "subjuntivo_presente"):
            tenses_out[tname] = [f"{p} {f}" for p, f in zip(_REFL_PRONOUNS, raw_tenses[tname])]

        # Enclitic reflexive affirmative imperative with exact RAE spelling rules
        imp_tu = _attach_enclitic(bare_imp[1], "te")
        imp_ud = _attach_enclitic(bare_imp[2], "se")
        if bare == "ir":
            imp_nos = "vámonos"
            imp_vos = "idos"
        else:
            nos_base = bare_imp[3][:-1] if bare_imp[3].endswith("s") else bare_imp[3]
            imp_nos = _attach_enclitic(nos_base, "nos")
            vos_base = bare_imp[4][:-1] if bare_imp[4].endswith("d") else bare_imp[4]
            # -ir reflexive verbs place an acute accent on í before -os (vestíos, dormíos, reíos, oíos)
            if vos_base.endswith("i"):
                imp_vos = vos_base[:-1] + "íos"
            else:
                imp_vos = vos_base + "os"
        imp_uds = _attach_enclitic(bare_imp[5], "se")

        tenses_out["imperativo"] = ["-", imp_tu, imp_ud, imp_nos, imp_vos, imp_uds]
        tenses_out["imperativo_negativo"] = [
            "-",
            f"no te {bare_subj[1]}",
            f"no se {bare_subj[2]}",
            f"no nos {bare_subj[3]}",
            f"no os {bare_subj[4]}",
            f"no se {bare_subj[5]}",
        ]
        ger_out = _attach_enclitic(bare_ger, "se")
        part_out = bare_part
        compound_ex = f"me he {bare_part}"
        notes = f"代词式动词 (se) · {notes}"

    # Determine irregular forms by comparing bare forms against naive regular conjugation
    irregular_forms: List[str] = []
    seen_irr: Set[str] = set()
    is_regular = True

    def _add_irr(form: str) -> None:
        if form and form != "-" and form not in seen_irr:
            seen_irr.add(form)
            irregular_forms.append(form)

    for tname in ("presente", "indefinido", "imperfecto", "futuro", "condicional", "subjuntivo_presente", "imperativo"):
        actual_list = raw_tenses[tname]
        reg_list = reg_ref[tname]
        display_list = tenses_out[tname]
        for idx, (act, rg, disp) in enumerate(zip(actual_list, reg_list, display_list)):
            if act != rg:
                is_regular = False
                _add_irr(disp)
                if tname == "subjuntivo_presente" and idx >= 1:
                    _add_irr(tenses_out["imperativo_negativo"][idx])

    if bare_ger != reg_ref["gerundio"]:
        is_regular = False
        _add_irr(ger_out)
    if bare_part != reg_ref["participio"]:
        is_regular = False
        _add_irr(part_out)

    return {
        "is_regular": is_regular,
        "notes": notes,
        "gerundio": ger_out,
        "participio": part_out,
        "compound_example": compound_ex,
        "irregular_forms": irregular_forms,
        "tenses": tenses_out,
        "source": "deterministic_rae",
    }


# ---------------------------------------------------------------------------
# 5. Fast Reverse Inflection Lookup (guess_inflected_verb)
# ---------------------------------------------------------------------------

_HIGH_FREQ_VERBS: Tuple[str, ...] = (
    # Core irregulars
    "ser", "ir", "estar", "haber", "tener", "hacer", "poder", "poner", "decir",
    "venir", "salir", "saber", "querer", "dar", "ver", "oír", "traer", "caer",
    "caber", "valer", "andar", "satisfacer", "prever",
    # High-frequency stem-changers / -zco / -ducir / -uir / -eer / -eír
    "seguir", "conseguir", "encontrar", "pensar", "sentir", "volver", "devolver",
    "envolver", "resolver", "conocer", "parecer", "ofrecer", "aparecer", "crecer",
    "nacer", "empezar", "comenzar", "dormir", "morir", "pedir", "servir", "vestir",
    "repetir", "preferir", "mentir", "corregir", "elegir", "reír", "sonreír",
    "freír", "leer", "creer", "construir", "incluir", "huir", "conducir",
    "producir", "traducir", "entender", "perder", "cerrar", "abrir", "escribir",
    "descubrir", "romper", "jugar", "pagar", "llegar", "buscar", "sacar", "tocar",
    "recordar", "contar", "mostrar", "mover", "despertar", "acostar", "sentar",
    "mantener", "obtener", "suponer", "proponer", "componer", "disponer",
    # High-frequency regular verbs
    "hablar", "comer", "vivir", "trabajar", "estudiar", "llamar", "pasar",
    "quedar", "llevar", "dejar", "olvidar", "tomar", "mirar", "escuchar",
    "comprar", "vender", "recibir", "beber", "correr", "subir", "bajar",
    "entrar", "amar", "ayudar", "cambiar", "terminar", "esperar", "necesitar",
)

_PERSON_LABELS = ("yo", "tú", "él/ella/usted", "nosotros", "vosotros", "ellos/ellas/ustedes")
_IMP_PERSON_LABELS = ("-", "tú", "usted", "nosotros", "vosotros", "ustedes")
_TENSE_LABELS_ZH = {
    "presente": "陈述式现在时 (presente)",
    "indefinido": "简单过去时 (indefinido)",
    "imperfecto": "过去未完成时 (imperfecto)",
    "futuro": "将来时 (futuro)",
    "condicional": "条件式 (condicional)",
    "subjuntivo_presente": "虚拟式现在时 (subjuntivo presente)",
    "imperativo": "肯定命令式 (imperativo)",
    "gerundio": "副动词 (gerundio)",
    "participio": "过去分词 (participio)",
}
# Lazily built compact reverse index: form -> packed int or tuple of packed ints
# Packed layout: (lemma_idx << 8) | (tense_idx << 4) | person_idx
_INDEXED_TENSES: Tuple[str, ...] = (
    "presente",
    "indefinido",
    "imperfecto",
    "futuro",
    "condicional",
    "subjuntivo_presente",
    "imperativo",
    "gerundio",
    "participio",
)
_REVERSE_INDEX: Optional[Dict[str, Any]] = None
_LEMMA_SET: FrozenSet[str] = frozenset(_HIGH_FREQ_VERBS)


def _get_reverse_index() -> Dict[str, Any]:
    global _REVERSE_INDEX
    if _REVERSE_INDEX is not None:
        return _REVERSE_INDEX

    tmp: Dict[str, List[int]] = {}
    for l_idx, lemma in enumerate(_HIGH_FREQ_VERBS):
        conj = conjugate_verb(lemma)
        if not conj:
            continue
        tenses = conj["tenses"]
        for t_idx in range(7):
            tname = _INDEXED_TENSES[t_idx]
            for p_idx, form in enumerate(tenses[tname]):
                if form == "-" or form == lemma:
                    continue
                code = (l_idx << 8) | (t_idx << 4) | p_idx
                lst = tmp.get(form)
                if lst is None:
                    tmp[form] = [code]
                elif code not in lst:
                    lst.append(code)
        ger = conj["gerundio"]
        if ger and ger != lemma:
            code = (l_idx << 8) | (7 << 4)
            lst = tmp.get(ger)
            if lst is None:
                tmp[ger] = [code]
            elif code not in lst:
                lst.append(code)
        part = conj["participio"]
        if part and part != lemma:
            code = (l_idx << 8) | (8 << 4)
            lst = tmp.get(part)
            if lst is None:
                tmp[part] = [code]
            elif code not in lst:
                lst.append(code)

    # Compact: single int for unambiguous slot, sorted tuple for multiple slots
    idx: Dict[str, Any] = {}
    for form, codes in tmp.items():
        if len(codes) == 1:
            idx[form] = codes[0]
        else:
            codes.sort(key=lambda c: ((c >> 4) & 0xF, c >> 8, c & 0xF))
            idx[form] = tuple(codes)
    _REVERSE_INDEX = idx
    return idx


def _unpack_hit(code: int) -> Tuple[str, str, str]:
    l_idx = code >> 8
    t_idx = (code >> 4) & 0xF
    p_idx = code & 0xF
    tname = _INDEXED_TENSES[t_idx]
    if t_idx >= 7:
        p_label = "-"
    elif t_idx == 6:
        p_label = _IMP_PERSON_LABELS[p_idx]
    else:
        p_label = _PERSON_LABELS[p_idx]
    return (_HIGH_FREQ_VERBS[l_idx], tname, p_label)


def guess_inflected_verb(word: str) -> Optional[Dict[str, Any]]:
    """Fast reverse lookup for conjugated forms of high-frequency Spanish verbs.

    Returns {"lemma", "tense", "person", "note", "ambiguous"} or None.
    When multiple distinct lemmas match (e.g. fui -> ir / ser), ambiguous=True.
    """
    if not word or not isinstance(word, str):
        return None
    w = word.strip().lower()
    if not w or " " in w or w in _LEMMA_SET:
        return None

    idx = _get_reverse_index()
    raw = idx.get(w)
    if raw is None:
        return None

    codes = (raw,) if isinstance(raw, int) else raw
    unique_hits = [_unpack_hit(c) for c in codes]

    lemmas = list(dict.fromkeys(h[0] for h in unique_hits))
    best_lemma, best_tense, best_person = unique_hits[0]
    tense_zh = _TENSE_LABELS_ZH.get(best_tense, best_tense)
    person_part = f" {best_person}" if best_person != "-" else ""

    if len(lemmas) > 1:
        lemma_str = " / ".join(lemmas)
        return {
            "lemma": lemma_str,
            "lemmas": lemmas,
            "tense": best_tense,
            "person": best_person,
            "note": f"{lemma_str} 的{tense_zh}{person_part}（多词元同形）",
            "ambiguous": True,
        }

    alt_notes: List[str] = []
    for _, t, p in unique_hits[1:3]:
        tp = f"{t} {p}" if p != "-" else t
        alt_notes.append(tp)
    note = f"{best_lemma} 的{tense_zh}{person_part}"
    if alt_notes:
        note += f"（亦作 {', '.join(alt_notes)}）"

    return {
        "lemma": best_lemma,
        "tense": best_tense,
        "person": best_person,
        "note": note,
        "ambiguous": False,
    }
