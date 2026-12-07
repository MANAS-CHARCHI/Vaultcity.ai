import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.schemas.conversation import ChatMessageResponse
from app.services import vector_file_search as vfs
from app.services.vector_file_search import SIMILARITY_THRESHOLD, search_best_matching_vault_file


class _FakeScalarRes:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return self

    def all(self):
        return self._items


class _FakeDB:
    def __init__(self, files, chunks):
        self._files = files
        self._chunks = chunks
        self.calls = 0

    async def execute(self, stmt):
        self.calls += 1
        return _FakeScalarRes(self._files if self.calls == 1 else self._chunks)


@pytest.mark.asyncio
async def test_vector_file_search_returns_top_file_only_above_80(monkeypatch):
    uid = str(uuid.uuid4())
    fid1, fid2 = uuid.uuid4(), uuid.uuid4()
    fake_files = [
        SimpleNamespace(
            id=fid1,
            user_id=uuid.UUID(uid),
            filename="PanCard.jpg",
            original_filename="PanCard.jpg",
            document_type="Identity Document",
            category="Identity",
            description="PAN card scan",
            mime_type="image/jpeg",
            file_size=2048,
            page_count=1,
            scan_status="indexed",
        ),
        SimpleNamespace(
            id=fid2,
            user_id=uuid.UUID(uid),
            filename="aadhaar_manas.pdf",
            original_filename="aadhaar_manas.pdf",
            document_type="Identity Document",
            category="Identity",
            description="Aadhaar document",
            mime_type="application/pdf",
            file_size=4096,
            page_count=1,
            scan_status="indexed",
        ),
    ]
    fake_chunks = [
        SimpleNamespace(
            file_id=fid1,
            chunk_index=0,
            page_number=1,
            content="INCOME TAX DEPARTMENT GOVT OF INDIA BIJAY KUMAR CHARCHI",
        ),
    ]

    async def fake_search_similar(**kwargs):
        return [
            {
                "file_id": str(fid1),
                "page_number": 1,
                "content": fake_chunks[0].content,
                "similarity": 0.22,
            }
        ]

    monkeypatch.setattr(vfs.vector_service, "search_similar", fake_search_similar)

    res = await search_best_matching_vault_file(
        query="what is my pan number",
        user_id=uid,
        db=_FakeDB(fake_files, fake_chunks),
    )

    assert res["reply"] == ""
    assert res["tokens_used"] == 0
    assert res["matched_file"] is not None
    assert res["matched_file"]["filename"] == "PanCard.jpg"
    assert res["matched_file"]["similarity"] > SIMILARITY_THRESHOLD
    assert len(res["sources"]) == 1

    # Verify ChatMessageResponse hydrates matched_file from DB sources JSONB
    schema_obj = ChatMessageResponse(
        id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        sender="assistant",
        content=res["reply"],
        sources=res["sources"],
        tokens_used=0,
        created_at=datetime.now(timezone.utc),
    )
    assert schema_obj.matched_file is not None
    assert schema_obj.matched_file["filename"] == "PanCard.jpg"


@pytest.mark.asyncio
async def test_vector_file_search_returns_no_result_when_not_above_80(monkeypatch):
    uid = str(uuid.uuid4())
    fid1 = uuid.uuid4()
    fake_files = [
        SimpleNamespace(
            id=fid1,
            user_id=uuid.UUID(uid),
            filename="PanCard.jpg",
            original_filename="PanCard.jpg",
            document_type="Identity Document",
            category="Identity",
            description="PAN card scan",
            mime_type="image/jpeg",
            file_size=2048,
            page_count=1,
            scan_status="indexed",
        ),
    ]

    async def fake_search_similar(**kwargs):
        return [
            {
                "file_id": str(fid1),
                "page_number": 1,
                "content": "INCOME TAX DEPARTMENT GOVT OF INDIA",
                "similarity": 0.12,
            }
        ]

    monkeypatch.setattr(vfs.vector_service, "search_similar", fake_search_similar)

    res = await search_best_matching_vault_file(
        query="driving license",
        user_id=uid,
        db=_FakeDB(fake_files, []),
    )

    assert res["matched_file"] is None
    assert res["sources"] == []
    assert res["reply"] == "No result found"
    assert res["tokens_used"] == 0
