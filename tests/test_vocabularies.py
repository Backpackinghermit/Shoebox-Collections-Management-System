"""Tests for the optional Controlled Vocabularies module."""

from __future__ import annotations

import io

from sqlalchemy import select

from app.models import CollectionObject, Vocabulary, VocabularyTerm


def _setup_with_vocabularies(client, *, enable_vocab: bool = True) -> None:
    data = {
        "institution_name": "Test Historical Society",
        "admin_username": "admin",
        "admin_display_name": "Admin",
        "admin_password": "strong-password-123",
        "enable_exhibitions": "true",
        "backup_frequency": "daily",
    }
    if enable_vocab:
        data["enable_vocabularies"] = "true"
    resp = client.post("/setup", data=data, follow_redirects=False)
    assert resp.status_code == 303


def test_vocabularies_disabled_returns_404(client):
    _setup_with_vocabularies(client, enable_vocab=False)
    resp = client.get("/vocabularies")
    assert resp.status_code == 404
    home = client.get("/")
    assert 'href="/vocabularies"' not in home.text


def test_vocabularies_full_workflow(client, app_instance):
    _setup_with_vocabularies(client, enable_vocab=True)

    # Does NOT appear in top nav bar; appears in Settings sidebar for admins
    home = client.get("/")
    assert 'href="/vocabularies"' not in home.text
    settings_page = client.get("/settings")
    assert settings_page.status_code == 200
    assert 'href="/settings/locations"' in settings_page.text
    assert 'href="/vocabularies"' in settings_page.text
    assert settings_page.text.index('href="/settings/locations"') < settings_page.text.index('href="/vocabularies"')

    loc_page = client.get("/settings/locations")
    assert loc_page.status_code == 200
    assert "Locations" in loc_page.text

    # First visit seeds default vocabularies (Object Types, Materials / Medium, Keywords)
    page = client.get("/vocabularies")
    assert page.status_code == 200
    assert "Object Types" in page.text
    assert "Materials / Medium" in page.text
    assert "Keywords" in page.text
    assert "Settings" in page.text

    with app_instance.state.session_factory() as db:
        obj_type_vocab = db.execute(
            select(Vocabulary).where(Vocabulary.vocab_key == "object_type")
        ).scalar_one()
        vocab_id = obj_type_vocab.id

    # Add parent term and child term
    r_parent = client.post(
        f"/vocabularies/{vocab_id}/terms",
        data={"term": "Furnishings", "code": "02", "scope_note": "Interior household items."},
        follow_redirects=False,
    )
    assert r_parent.status_code == 303
    assert "msg=term_added" in r_parent.headers["location"]

    with app_instance.state.session_factory() as db:
        parent = db.execute(
            select(VocabularyTerm).where(VocabularyTerm.term == "Furnishings")
        ).scalar_one()
        parent_id = parent.id

    r_child = client.post(
        f"/vocabularies/{vocab_id}/terms",
        data={
            "term": "Quilt",
            "parent_id": str(parent_id),
            "code": "02-01",
            "synonyms": "bedcover, patchwork quilt",
        },
        follow_redirects=False,
    )
    assert r_child.status_code == 303

    # CSV import with parent linkage and duplicate skip
    csv_data = (
        "term,parent,code,synonyms,scope_note\n"
        "Quilt,Furnishings,02-01,bedcover,Duplicate should skip\n"
        "Ceramic,Furnishings,02-02,pottery,Fired clay vessels\n"
        "Stoneware,Ceramic,02-02a,,High-fired ceramic\n"
    ).encode("utf-8")
    r_imp = client.post(
        f"/vocabularies/{vocab_id}/import",
        files={"file": ("terms.csv", io.BytesIO(csv_data), "text/csv")},
        follow_redirects=False,
    )
    assert r_imp.status_code == 303
    assert "msg=imported" in r_imp.headers["location"]

    # Create objects with drifted spellings for object_type
    client.post(
        "/objects/new",
        data={"accession_number": "2026.1", "title": "Blue Quilt", "object_type": "quilt"},
    )
    client.post(
        "/objects/new",
        data={"accession_number": "2026.2", "title": "Old Crock", "object_type": "jug"},
    )

    # New object form shows datalist autocomplete backed by approved terms
    new_form = client.get("/objects/new")
    assert 'list="vocab_list_object_type"' in new_form.text
    assert '<option value="Quilt">' in new_form.text
    assert '<option value="Stoneware">' in new_form.text

    # Object detail page labels the field "Object type" (not "Object name")
    with app_instance.state.session_factory() as db:
        first_obj = db.execute(
            select(CollectionObject).where(CollectionObject.accession_number == "2026.1")
        ).scalar_one()
        first_obj_id = first_obj.id
    detail_page = client.get(f"/objects/{first_obj_id}")
    assert detail_page.status_code == 200
    assert "Object type" in detail_page.text
    assert "Object name" not in detail_page.text

    # Suggest endpoint matches synonyms
    sug = client.get("/vocabularies/suggest", params={"field": "object_type", "q": "bedcover"})
    assert sug.status_code == 200
    items = sug.json()["items"]
    assert any(item["term"] == "Quilt" for item in items)

    # Uncontrolled values appear on the vocabulary page
    page2 = client.get(f"/vocabularies?id={vocab_id}")
    assert "quilt" in page2.text
    assert "jug" in page2.text

    # Merge "quilt" -> "Quilt" and save old spelling as synonym
    with app_instance.state.session_factory() as db:
        quilt_term = db.execute(
            select(VocabularyTerm).where(VocabularyTerm.term == "Quilt")
        ).scalar_one()
        quilt_id = quilt_term.id

    r_merge = client.post(
        f"/vocabularies/{vocab_id}/merge",
        data={"source_value": "quilt", "target_term_id": str(quilt_id), "save_as_synonym": "true"},
        follow_redirects=False,
    )
    assert r_merge.status_code == 303
    assert "msg=merged" in r_merge.headers["location"]

    # Adopt "jug" as a new approved term
    r_adopt = client.post(
        f"/vocabularies/{vocab_id}/adopt",
        data={"source_value": "jug"},
        follow_redirects=False,
    )
    assert r_adopt.status_code == 303
    assert "msg=term_adopted" in r_adopt.headers["location"]

    with app_instance.state.session_factory() as db:
        obj1 = db.execute(
            select(CollectionObject).where(CollectionObject.accession_number == "2026.1")
        ).scalar_one()
        assert obj1.object_type == "Quilt"
        assert (
            db.execute(
                select(VocabularyTerm).where(VocabularyTerm.term == "jug")
            ).scalar_one_or_none()
            is not None
        )

    # Turning off vocabularies hides it from Settings while keeping object data intact
    r_off = client.post("/settings/features/vocabularies/toggle", data={"enabled": "false"})
    assert r_off.status_code == 303
    assert client.get("/vocabularies").status_code == 404
    settings_off = client.get("/settings")
    assert 'href="/vocabularies"' not in settings_off.text
    new_form_off = client.get("/objects/new")
    assert 'list="vocab_list_object_type"' not in new_form_off.text


def test_vocabularies_management_is_admin_only(client):
    _setup_with_vocabularies(client, enable_vocab=True)
    client.post(
        "/settings/users/create",
        data={
            "username": "staff",
            "display_name": "Staff User",
            "email": "staff@example.org",
            "password": "staff-password-123",
            "role": "user",
        },
    )
    client.post("/logout")
    client.post("/login", data={"username": "staff", "password": "staff-password-123"})

    assert client.get("/vocabularies").status_code == 403
    assert client.post("/vocabularies/new", data={"name": "Nope"}).status_code == 403
    assert client.get("/vocabularies/suggest", params={"field": "object_type"}).status_code == 200


def test_vocabulary_can_create_and_link_custom_text_field(client, app_instance):
    from app.models import CustomFieldDefinition, CustomFieldValue

    _setup_with_vocabularies(client, enable_vocab=True)

    # Create a new vocabulary that automatically creates a matching custom text field
    r_new = client.post(
        "/vocabularies/new",
        data={
            "name": "Railroad Line",
            "create_custom_field": "true",
            "mode": "suggested",
            "description": "Historic rail lines represented in the collection.",
        },
        follow_redirects=False,
    )
    assert r_new.status_code == 303
    assert "msg=vocab_created" in r_new.headers["location"]

    with app_instance.state.session_factory() as db:
        vocab = db.execute(
            select(Vocabulary).where(Vocabulary.name == "Railroad Line")
        ).scalar_one()
        cf = db.execute(
            select(CustomFieldDefinition).where(CustomFieldDefinition.label == "Railroad Line")
        ).scalar_one()
        assert vocab.target_field == f"custom:{cf.id}"
        vocab_id, cf_id = vocab.id, cf.id

    # Add an approved term
    client.post(
        f"/vocabularies/{vocab_id}/terms",
        data={"term": "Pennsylvania Railroad"},
        follow_redirects=False,
    )

    # New object form renders the custom field wired to the vocabulary datalist
    new_html = client.get("/objects/new").text
    assert f'list="vocab_list_custom_{cf_id}"' in new_html
    assert f'id="vocab_list_custom_{cf_id}"' in new_html
    assert '<option value="Pennsylvania Railroad">' in new_html

    # Create an object with an uncontrolled value in the custom field
    client.post(
        "/objects/new",
        data={
            "accession_number": "2026.77",
            "title": "Brass Lantern",
            f"cf_{cf_id}": "PRR",
        },
        follow_redirects=False,
    )

    # Uncontrolled value shows up on the vocabulary page
    vpage = client.get(f"/vocabularies?id={vocab_id}").text
    assert "PRR" in vpage

    # Merge "PRR" -> "Pennsylvania Railroad"
    with app_instance.state.session_factory() as db:
        target_term = db.execute(
            select(VocabularyTerm).where(
                VocabularyTerm.vocabulary_id == vocab_id,
                VocabularyTerm.term == "Pennsylvania Railroad",
            )
        ).scalar_one()
        target_id = target_term.id

    r_merge = client.post(
        f"/vocabularies/{vocab_id}/merge",
        data={"source_value": "PRR", "target_term_id": str(target_id), "save_as_synonym": "true"},
        follow_redirects=False,
    )
    assert r_merge.status_code == 303
    assert "msg=merged" in r_merge.headers["location"]

    with app_instance.state.session_factory() as db:
        cfv = db.execute(
            select(CustomFieldValue).where(CustomFieldValue.field_id == cf_id)
        ).scalar_one()
        assert cfv.value_text == "Pennsylvania Railroad"
        term_after = db.get(VocabularyTerm, target_id)
        assert term_after is not None and "PRR" in (term_after.synonyms or "")


def test_only_one_vocabulary_allowed_per_field(client, app_instance):
    _setup_with_vocabularies(client, enable_vocab=True)
    # Seed default vocabularies (Object Types -> object_type, Materials / Medium -> medium, Keywords -> keywords)
    page = client.get("/vocabularies")
    assert page.status_code == 200
    assert "(linked to Object Types)" in page.text

    # Trying to create a second vocabulary on object_type is rejected
    dup = client.post(
        "/vocabularies/new",
        data={"name": "Second Object Types", "target_field": "object_type"},
        follow_redirects=False,
    )
    assert dup.status_code == 303
    assert "err=" in dup.headers["location"]
    assert "already+linked" in dup.headers["location"]

    # Trying to edit Keywords to also point at object_type is rejected
    with app_instance.state.session_factory() as db:
        kw_vocab = db.execute(
            select(Vocabulary).where(Vocabulary.vocab_key == "keywords")
        ).scalar_one()
        kw_id = kw_vocab.id

    edit_dup = client.post(
        f"/vocabularies/{kw_id}/edit",
        data={"name": "Keywords", "target_field": "object_type", "mode": "suggested"},
        follow_redirects=False,
    )
    assert edit_dup.status_code == 303
    assert "err=" in edit_dup.headers["location"]
    assert "already+linked" in edit_dup.headers["location"]
