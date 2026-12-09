"""模拟集合丢失和空集合，确保生产不会静默创建或误报健康。"""
import importlib.util
import ast
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest


@pytest.fixture
def module():
    settings = SimpleNamespace(APP_ENV="prod", MILVUS_HOST="fixture", MILVUS_PORT=19530,
        MILVUS_COLLECTION_NAME="recipe_vectors", MILVUS_EMBEDDING_DIM=1024,
        DEV_BOOK_COLLECTION="dev_book_chunks", NAMING_KNOWLEDGE_COLLECTION="naming_knowledge")
    client = Mock()
    path = Path(__file__).parents[2] / "app/database/milvus.py"
    spec = importlib.util.spec_from_file_location("milvus_guard_fixture", path)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict("sys.modules", {
        "app.config": SimpleNamespace(settings=settings),
        "pymilvus": SimpleNamespace(MilvusClient=Mock(return_value=client)),
    }):
        spec.loader.exec_module(mod)
    return mod, settings, client


@pytest.mark.parametrize("environment", ["prod", "production", "staging"])
def test_missing_production_collection_never_creates(module, environment):
    mod, settings, client = module
    settings.APP_ENV = environment
    client.has_collection.return_value = False
    with pytest.raises(RuntimeError, match="阻止自动创建"):
        mod.init_milvus_collection()
    client.create_collection.assert_not_called()


def test_development_can_create_collection(module):
    mod, settings, client = module
    settings.APP_ENV = "dev"
    client.has_collection.return_value = False
    mod.init_milvus_collection()
    client.create_collection.assert_called_once()


def test_empty_production_collection_is_unhealthy(module):
    mod, _, client = module
    client.get_collection_stats.return_value = {"row_count": 0}
    with pytest.raises(RuntimeError, match="集合为空"):
        mod.check_milvus_data()


def test_missing_book_collection_is_unhealthy(module):
    mod, _, client = module
    client.get_collection_stats.side_effect = [{"row_count": 50000}, RuntimeError("missing")]
    with pytest.raises(RuntimeError, match="missing"):
        mod.check_milvus_data()


def test_all_production_datasets_are_checked(module):
    mod, _, client = module
    client.get_collection_stats.side_effect = [{"row_count": n} for n in [50000, 2166, 1260]]
    assert mod.check_milvus_data() == {
        "recipe_vectors": 50000, "dev_book_chunks": 2166, "naming_knowledge": 1260}


@pytest.mark.parametrize("failed", [None, "milvus", "redis", "neo4j"])
def test_health_http_status_reflects_missing_data(failed):
    # 运行真实路由函数；隔离导入，以免测试初始化外部数据库/LLM 客户端。
    from fastapi import FastAPI, Response
    from fastapi.testclient import TestClient
    from starlette.concurrency import run_in_threadpool
    from unittest.mock import AsyncMock

    app = FastAPI()
    @asynccontextmanager
    async def connection():
        yield SimpleNamespace(execute=AsyncMock())

    source = (Path(__file__).parents[2] / "app/main.py").read_text()
    handler = next(n for n in ast.parse(source).body
                   if isinstance(n, ast.AsyncFunctionDef) and n.name == "health_check")
    check = Mock(side_effect=RuntimeError("missing data") if failed == "milvus" else None)
    namespace = {"asyncio": asyncio, "app": app, "Response": Response, "text": lambda sql: sql,
                 "engine": SimpleNamespace(connect=connection),
                 "run_in_threadpool": run_in_threadpool}
    exec(compile(ast.Module(body=[handler], type_ignores=[]), "health_handler", "exec"), namespace)
    with patch.dict("sys.modules", {
        "app.database.milvus": SimpleNamespace(check_milvus_data=check),
        "app.database.neo4j": SimpleNamespace(neo4j_graph=SimpleNamespace(
            ping=Mock(side_effect=TimeoutError() if failed == "neo4j" else None))),
        "app.database.redis": SimpleNamespace(redis_client=SimpleNamespace(
            ping=AsyncMock(side_effect=TimeoutError() if failed == "redis" else None))),
    }), TestClient(app) as client:
        response = client.get("/health")
    if failed:
        assert response.json()["services"][failed] == "fail"
    assert response.status_code == (503 if failed else 200)
    assert response.json()["status"] == ("degraded" if failed else "ok")
