"""显式启用的离线测试插件：pytest -p tests.offline_services ...。

阻止导入模块时建立 Milvus/Neo4j 连接；测试中的检索必须单独打桩，
未打桩的调用会立即失败，不会伪装成成功或访问真实服务。
"""
from contextlib import ExitStack
from unittest.mock import Mock, patch

_stack = ExitStack()


def pytest_configure(config):
    _stack.enter_context(patch.dict('os.environ', {'LANGSMITH_TRACING': 'false'}))
    _stack.enter_context(patch('pymilvus.MilvusClient', return_value=Mock(spec=[])))
    driver = Mock(spec=['verify_connectivity', 'session'])
    driver.session.side_effect = AssertionError('离线测试必须显式模拟 Neo4j 查询')
    _stack.enter_context(patch('neo4j.GraphDatabase.driver', return_value=driver))


def pytest_unconfigure(config):
    _stack.close()
