from bds_lists import load_source_lists, match_source_lists, normalize


def test_normalize_drops_suffixes_and_accents():
    assert normalize("Motorola Solutions, Inc.") == "motorola solutions"
    assert normalize("Café Café Israel Ltd.") == "cafe cafe israel"
    assert normalize("Alphabet Inc. (Class A)") == "alphabet"


def test_alias_covers_names_that_differ_from_the_index():
    hits = match_source_lists({"GOOGL": "Alphabet Inc. (Class A)", "GOOG": "GOOG"})
    assert set(hits) == {"GOOGL", "GOOG"}


def test_exact_and_fuzzy_name_match():
    data = {"sources": {"t": {"names": ["TripAdvisor, Inc.", "Heidelberg Materials AG"]}},
            "aliases": {}}
    hits = match_source_lists({"TRIP": "Tripadvisor", "HEI": "Heidelberg Material"}, data)
    assert set(hits) == {"TRIP", "HEI"}


def test_unlisted_company_is_not_matched():
    hits = match_source_lists({"WSM": "Williams-Sonoma, Inc.", "EXPD": "Expeditors International"})
    assert hits == {}


def test_no_false_hit_on_similar_but_different_names():
    hits = match_source_lists({"DELL": "Dell Technologies", "DE": "Deere & Company",
                               "INTU": "Intuit Inc."})
    assert set(hits) == {"DELL"}


def test_committed_file_loads():
    data = load_source_lists()
    assert len(data["sources"]["un_ohchr_settlements_db_2025"]["names"]) == 158
