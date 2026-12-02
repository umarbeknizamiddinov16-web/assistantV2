import asyncio

from app.db import Mongo


def run(coro):
    return asyncio.run(coro)


class FakeCollection:
    def __init__(self):
        self.indexes = []

    async def create_index(self, *args, **kwargs):
        assert len(args) == 1
        self.indexes.append((args[0], kwargs))


class FakeDatabase:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, FakeCollection())


class FakeClient:
    def __init__(self):
        self.admin = self

    async def command(self, _command):
        return {"ok": 1}


def test_mongo_connect_creates_indexes_using_motor_compatible_arguments():
    mongo = Mongo()
    mongo.client = FakeClient()
    mongo.db = FakeDatabase()

    assert run(mongo.connect()) is True
    assert mongo.db.collections["account_recoveries"].indexes == [
        ("cleanup_at", {"expireAfterSeconds": 0}),
    ]
    assert mongo.db.collections["admin_audit_log"].indexes == [
        ([("created_at", -1)], {}),
    ]
