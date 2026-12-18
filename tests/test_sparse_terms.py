"""App-side BM25 sparse vectors (ADR-221 D6b): terms, hashing, weights and IDF."""

import math

from src.application.services import sparse_terms as st


def test_terms_are_nfc_casefolded_words_then_adjacent_pairs():
    decomposed = "Hợp Đồng".encode().decode()
    nfd = __import__("unicodedata").normalize("NFD", decomposed)
    assert st.tokens(nfd) == ["hợp", "đồng"]
    assert st.terms("Hợp đồng lao-động 2026") == [
        "hợp",
        "đồng",
        "lao",
        "động",
        "2026",
        "hợp đồng",
        "đồng lao",
        "lao động",
        "động 2026",
    ]
    assert st.tokens("x" * 100) == ["x" * st.MAX_TERM_CHARS]
    assert st.terms("--- ... ---") == []


def test_term_index_is_stable_32_bit_and_salted():
    first = st.term_index("hợp đồng")
    assert first == st.term_index("hợp đồng")
    assert 0 <= first < 2**32
    assert first != st.term_index("hợp")
    assert (
        int.from_bytes(
            __import__("hashlib").sha256("hợp đồng".encode()).digest()[:4], "big"
        )
        != first
    )


def test_document_vector_is_sorted_positive_and_saturating():
    vector = st.document_vector("bảo hiểm bảo hiểm bảo hiểm xã hội")
    assert vector["indices"] == sorted(vector["indices"])
    assert len(set(vector["indices"])) == len(vector["indices"])
    assert all(value > 0 for value in vector["values"])
    weights = dict(zip(vector["indices"], vector["values"]))
    once = weights[st.term_index("xã")]
    thrice = weights[st.term_index("bảo")]
    assert once < thrice < (st.K1 + 1)
    # The same term weighs less in a longer chunk (length normalisation).
    long = st.document_vector("xã " + "khác " * 600)
    assert dict(zip(long["indices"], long["values"]))[st.term_index("xã")] < once
    assert st.document_terms(vector) == vector["indices"]


def test_a_chunk_without_words_gets_a_term_no_query_can_match():
    vector = st.document_vector("---- ==== ....")
    assert vector["indices"] == [st.term_index(st.EMPTY_TERM)]
    for query in ("----", "empty", "\x00empty", " "):
        assert st.term_index(st.EMPTY_TERM) not in st.query_indices(query)


def test_query_indices_are_distinct_capped_and_keep_words_first():
    assert st.query_indices("a a a") == [st.term_index("a"), st.term_index("a a")]
    words = " ".join(f"w{number}" for number in range(40))
    indices = st.query_indices(words)
    assert len(indices) == st.MAX_QUERY_TERMS
    assert indices == [st.term_index(f"w{number}") for number in range(32)]
    assert st.query_indices("!!!") == []


def test_idf_is_positive_and_falls_with_document_frequency():
    values = [st.idf(100, frequency) for frequency in (1, 10, 50, 100)]
    assert all(value > 0 for value in values)
    assert values == sorted(values, reverse=True)
    assert math.isclose(st.idf(100, 1), math.log(1 + 99.5 / 1.5))
