"""Tests for Boolean, natural-language, and controlled-vocabulary-aware search."""

from __future__ import annotations

from sqlalchemy import select

from app.models import CustomFieldDefinition, Vocabulary, VocabularyTerm


def _setup_catalog(client, app_instance, *, enable_vocab: bool = True):
    data = {
        "institution_name": "Search Test Museum",
        "admin_username": "admin",
        "admin_display_name": "Admin",
        "admin_password": "strong-password-123",
        "enable_exhibitions": "true",
        "backup_frequency": "daily",
    }
    if enable_vocab:
        data["enable_vocabularies"] = "true"
    assert client.post("/setup", data=data, follow_redirects=False).status_code == 303

    # Create locations
    client.post("/settings/locations/create", data={"name": "Vault B"})
    client.post("/settings/locations/create", data={"name": "Gallery 1"})
    with app_instance.state.session_factory() as db:
        from app.models import Location

        vault_id = db.execute(select(Location.id).where(Location.name == "Vault B")).scalar_one()
        gal_id = db.execute(select(Location.id).where(Location.name == "Gallery 1")).scalar_one()

    # Create sample objects
    client.post(
        "/objects/new",
        data={
            "accession_number": "1885.1",
            "title": "Indigo Cotton Quilt",
            "object_type": "Quilt",
            "maker": "Unknown, Ohio",
            "date_display": "1885",
            "medium": "Cotton, indigo dye",
            "status": "In storage",
            "current_location_id": str(vault_id),
        },
    )
    client.post(
        "/objects/new",
        data={
            "accession_number": "1912.2",
            "title": "Brass Oil Lamp",
            "object_type": "Lamp",
            "maker": "Smith Metalworks",
            "date_display": "1912",
            "medium": "Brass, glass",
            "status": "On view",
            "current_location_id": str(gal_id),
        },
    )
    client.post(
        "/objects/new",
        data={
            "accession_number": "1870.3",
            "title": "Salt-Glazed Crock",
            "object_type": "Stoneware",
            "maker": "Ohio Pottery",
            "date_display": "1870–1878",
            "medium": "Stoneware clay",
            "status": "In storage",
            "condition": "Needs conservation",
            "current_location_id": str(vault_id),
        },
    )
    r_chair = client.post(
        "/objects/new",
        data={
            "accession_number": "1960.4",
            "title": "Retired Chair",
            "object_type": "Chair",
            "date_display": "1960",
            "status": "In storage",
        },
        follow_redirects=False,
    )
    chair_id = int(r_chair.headers["location"].split("/objects/")[1].split("?")[0])
    assert (
        client.post(
            f"/objects/{chair_id}/deaccession",
            data={"confirmation_text": "DEACCESSION", "reason": "Test deaccession"},
            follow_redirects=False,
        ).status_code
        == 303
    )


def test_boolean_search_and_field_prefixes(client, app_instance):
    _setup_catalog(client, app_instance, enable_vocab=False)

    # Implicit AND across title and medium
    r_and = client.get("/", params={"q": "indigo quilt"})
    assert r_and.status_code == 200
    assert "Indigo Cotton Quilt" in r_and.text
    assert "Brass Oil Lamp" not in r_and.text

    # OR + NOT + parentheses
    r_bool = client.get("/", params={"q": "(quilt OR lamp) NOT brass"})
    assert "Indigo Cotton Quilt" in r_bool.text
    assert "Brass Oil Lamp" not in r_bool.text
    assert "Salt-Glazed Crock" not in r_bool.text

    # Minus negation and exact phrase
    r_phrase = client.get("/", params={"q": '"oil lamp" -cotton'})
    assert "Brass Oil Lamp" in r_phrase.text
    assert "Indigo Cotton Quilt" not in r_phrase.text

    # Field prefixes
    r_type = client.get("/", params={"q": "type:stoneware"})
    assert "Salt-Glazed Crock" in r_type.text
    assert "Indigo Cotton Quilt" not in r_type.text

    r_loc = client.get("/", params={"q": 'location:"vault b"'})
    assert "Indigo Cotton Quilt" in r_loc.text
    assert "Salt-Glazed Crock" in r_loc.text
    assert "Brass Oil Lamp" not in r_loc.text

    r_date = client.get("/", params={"q": "date:1850..1900"})
    assert "Indigo Cotton Quilt" in r_date.text
    assert "Salt-Glazed Crock" in r_date.text
    assert "Brass Oil Lamp" not in r_date.text

    # Malformed queries never error
    for bad_q in ("(quilt", "quilt OR", "show me the"):
        resp = client.get("/", params={"q": bad_q})
        assert resp.status_code == 200


def test_natural_language_search_and_interpreted_chips(client, app_instance):
    _setup_catalog(client, app_instance, enable_vocab=False)

    # Combined filler + decade + status phrase
    r = client.get("/", params={"q": "show me quilts from the 1880s in storage"})
    assert r.status_code == 200
    assert "Indigo Cotton Quilt" in r.text
    assert "Brass Oil Lamp" not in r.text
    assert "Salt-Glazed Crock" not in r.text
    assert "Interpreted:" in r.text
    assert "1880–1889" in r.text
    assert "In storage" in r.text

    # Before year
    r_before = client.get("/", params={"q": "before 1900"})
    assert "Indigo Cotton Quilt" in r_before.text
    assert "Salt-Glazed Crock" in r_before.text
    assert "Brass Oil Lamp" not in r_before.text

    # Century
    r_cent = client.get("/", params={"q": "19th century"})
    assert "Indigo Cotton Quilt" in r_cent.text
    assert "Brass Oil Lamp" not in r_cent.text

    # Negated status
    r_not_view = client.get("/", params={"q": "not on view"})
    assert "Indigo Cotton Quilt" in r_not_view.text
    assert "Salt-Glazed Crock" in r_not_view.text
    assert "Brass Oil Lamp" not in r_not_view.text

    # Conservation cue
    r_cons = client.get("/", params={"q": "needs conservation"})
    assert "Salt-Glazed Crock" in r_cons.text
    assert "Indigo Cotton Quilt" not in r_cons.text
    assert "Brass Oil Lamp" not in r_cons.text

    # Explicit deaccessioned search returns deaccessioned records
    r_deacc = client.get("/", params={"q": "deaccessioned"})
    assert "Retired Chair" in r_deacc.text


def test_vocabulary_synonym_hierarchy_and_custom_field_search(client, app_instance):
    _setup_catalog(client, app_instance, enable_vocab=True)
    # Seed default vocabularies
    assert client.get("/vocabularies").status_code == 200

    with app_instance.state.session_factory() as db:
        ot_vocab = db.execute(select(Vocabulary).where(Vocabulary.vocab_key == "object_type")).scalar_one()
        med_vocab = db.execute(select(Vocabulary).where(Vocabulary.vocab_key == "medium")).scalar_one()
        ot_id, med_id = ot_vocab.id, med_vocab.id

    # Hierarchy: Furnishings -> Quilt (synonym: bedcover), Furnishings -> Ceramic -> Stoneware
    client.post(f"/vocabularies/{ot_id}/terms", data={"term": "Furnishings", "code": "02"})
    with app_instance.state.session_factory() as db:
        furn_id = db.execute(select(VocabularyTerm.id).where(VocabularyTerm.term == "Furnishings")).scalar_one()
    client.post(
        f"/vocabularies/{ot_id}/terms",
        data={"term": "Quilt", "parent_id": str(furn_id), "synonyms": "bedcover, patchwork"},
    )
    client.post(
        f"/vocabularies/{ot_id}/terms",
        data={"term": "Ceramic", "parent_id": str(furn_id), "synonyms": "pottery"},
    )
    with app_instance.state.session_factory() as db:
        cer_id = db.execute(select(VocabularyTerm.id).where(VocabularyTerm.term == "Ceramic")).scalar_one()
    client.post(
        f"/vocabularies/{ot_id}/terms",
        data={"term": "Stoneware", "parent_id": str(cer_id)},
    )

    # Multi-value medium synonym: "textile fiber" -> "Cotton"
    client.post(
        f"/vocabularies/{med_id}/terms",
        data={"term": "Cotton", "synonyms": "textile fiber"},
    )

    # Custom-field vocabulary: "Railroad Line" with "Pennsylvania Railroad" (synonym: PRR)
    client.post(
        "/vocabularies/new",
        data={"name": "Railroad Line", "create_custom_field": "true", "mode": "suggested"},
    )
    with app_instance.state.session_factory() as db:
        rr_vocab = db.execute(select(Vocabulary).where(Vocabulary.name == "Railroad Line")).scalar_one()
        rr_cf = db.execute(select(CustomFieldDefinition).where(CustomFieldDefinition.label == "Railroad Line")).scalar_one()
        rr_vid, rr_cf_id = rr_vocab.id, rr_cf.id
    client.post(
        f"/vocabularies/{rr_vid}/terms",
        data={"term": "Pennsylvania Railroad", "synonyms": "PRR"},
    )
    client.post(
        "/objects/new",
        data={
            "accession_number": "1925.9",
            "title": "Brass Signal Lantern",
            f"cf_{rr_cf_id}": "Pennsylvania Railroad",
        },
    )

    # 1. Synonym search finds Quilt and displays Vocab chip
    r_syn = client.get("/", params={"q": "bedcover"})
    assert "Indigo Cotton Quilt" in r_syn.text
    assert "Brass Oil Lamp" not in r_syn.text
    assert "Vocab:" in r_syn.text
    assert "Quilt" in r_syn.text

    # 2. Broader->narrower hierarchy search: "furnishings" finds Quilt and Stoneware
    r_hier = client.get("/", params={"q": "furnishings"})
    assert "Indigo Cotton Quilt" in r_hier.text
    assert "Salt-Glazed Crock" in r_hier.text
    assert "Brass Oil Lamp" not in r_hier.text
    assert "narrower" in r_hier.text

    # 3. Multi-value medium token synonym match
    r_med = client.get("/", params={"q": '"textile fiber"'})
    assert "Indigo Cotton Quilt" in r_med.text
    assert "Salt-Glazed Crock" not in r_med.text

    # 4. Linked custom text field synonym match
    r_cf = client.get("/", params={"q": "PRR"})
    assert "Brass Signal Lantern" in r_cf.text
    assert "Indigo Cotton Quilt" not in r_cf.text

    # 5. Disabling vocabularies stops synonym expansion while keeping Boolean search working
    client.post("/settings/features/vocabularies/toggle", data={"enabled": "false"})
    r_off = client.get("/", params={"q": "bedcover"})
    assert "Indigo Cotton Quilt" not in r_off.text
    r_bool_off = client.get("/", params={"q": "indigo quilt"})
    assert "Indigo Cotton Quilt" in r_bool_off.text
