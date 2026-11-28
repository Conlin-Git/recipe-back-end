from pymilvus import MilvusClient
from app.config import settings

# 创建Milvus客户端
milvus_client = MilvusClient(
    uri=f"http://{settings.MILVUS_HOST}:{settings.MILVUS_PORT}"
)

# 只有开发环境允许自动创建；生产缺失集合必须调查持久化数据。
def init_milvus_collection():
    if not milvus_client.has_collection(collection_name=settings.MILVUS_COLLECTION_NAME):
        if settings.APP_ENV != "dev":
            raise RuntimeError("Milvus业务集合缺失，已阻止自动创建空集合，请检查持久化元数据")
        milvus_client.create_collection(
            collection_name=settings.MILVUS_COLLECTION_NAME,
            dimension=settings.MILVUS_EMBEDDING_DIM,
            metric_type="COSINE",
            id_type="int",
            auto_id=False,
        )
        print(f"✅ Milvus集合 {settings.MILVUS_COLLECTION_NAME} 创建成功")
    else:
        print(f"✅ Milvus集合 {settings.MILVUS_COLLECTION_NAME} 已存在")


def check_milvus_data():
    """检查业务集合，避免服务存活但数据不可见时误报健康。"""
    names = [settings.MILVUS_COLLECTION_NAME]
    if settings.APP_ENV != "dev":
        names.extend([settings.DEV_BOOK_COLLECTION, settings.NAMING_KNOWLEDGE_COLLECTION])
    counts = {}
    for name in dict.fromkeys(names):
        stats = milvus_client.get_collection_stats(collection_name=name, timeout=5)
        count = int(stats["row_count"])
        if settings.APP_ENV != "dev" and count <= 0:
            raise RuntimeError(f"Milvus业务集合为空：{name}")
        counts[name] = count
    return counts
