from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # 服务配置
    APP_ENV: str = "dev"
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000

    # CORS：允许跨域调用的前端域名，逗号分隔。生产环境改成正式前端域名
    # （allow_origins=["*"] 配 allow_credentials=True 会回显任意 Origin，等于无跨域防护）
    CORS_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173"

    @property
    def CORS_ORIGIN_LIST(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    # JWT（1 天有效期 + Redis 吊销列表，登出即失效）
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440

    # 登录/注册密码传输加密（RSA-OAEP）：PEM 私钥，换行用 \n 转义
    # 生成：openssl genrsa 2048。留空则启动时生成临时密钥（仅开发用）
    RSA_PRIVATE_KEY: str = ""

    # 对话大模型：智谱 BigModel（OpenAI 兼容接口，BASE_URL 须带 /api/paas/v4）
    ZHIPU_API_KEY: str = ""
    ZHIPU_BASE_URL: str = ""
    ZHIPU_LLM_MODEL: str = ""
    # 主对话模型服务商。生产默认保留智谱，本地可切到已验证可用的 SiliconFlow。
    LLM_PROVIDER: str = "zhipu"
    # 思考模式：disabled 关闭隐藏推理（实测可省 ~60% 生成时间，菜谱问答不需要深推理）；
    # GLM-4.5 系列与方舟同样支持 thinking.type 参数，需要更强推理质量时改 enabled，
    # 置空字符串则不传该参数
    LLM_THINKING: str = "disabled"

    @property
    def LLM_API_KEY(self) -> str:
        return self.SILICONFLOW_API_KEY if self.LLM_PROVIDER == "siliconflow" else self.ZHIPU_API_KEY

    @property
    def LLM_BASE_URL(self) -> str:
        return self.SILICONFLOW_BASE_URL if self.LLM_PROVIDER == "siliconflow" else self.ZHIPU_BASE_URL

    @property
    def LLM_MODEL(self) -> str:
        return self.SILICONFLOW_LLM_MODEL if self.LLM_PROVIDER == "siliconflow" else self.ZHIPU_LLM_MODEL

    # Embedding（可以是和对话不同的服务商）
    EMBEDDING_PROVIDER: str = "siliconflow"
    QWEN_API_KEY: str = ""
    QWEN_BASE_URL: str = ""
    QWEN_EMBEDDING_MODEL: str = ""
    # 硅基流动（SiliconFlow）embedding，OpenAI 兼容接口，bge-m3 输出 1024 维
    SILICONFLOW_API_KEY: str = ""
    SILICONFLOW_BASE_URL: str = "https://api.siliconflow.cn/v1"
    SILICONFLOW_EMBEDDING_MODEL: str = "BAAI/bge-m3"
    # 硅基流动免费 LLM（用于 RAG 检索结果的常识校验）
    SILICONFLOW_LLM_MODEL: str = "Qwen/Qwen2.5-7B-Instruct"
    # 硅基流动免费 rerank 模型（检索后、校验前做交叉编码器重排）
    SILICONFLOW_RERANK_MODEL: str = "BAAI/bge-reranker-v2-m3"

    @property
    def EMBEDDING_API_KEY(self) -> str:
        return {"qwen": self.QWEN_API_KEY, "zhipu": self.ZHIPU_API_KEY, "siliconflow": self.SILICONFLOW_API_KEY}[self.EMBEDDING_PROVIDER]

    @property
    def EMBEDDING_BASE_URL(self) -> str:
        return {"qwen": self.QWEN_BASE_URL, "zhipu": self.ZHIPU_BASE_URL, "siliconflow": self.SILICONFLOW_BASE_URL}[self.EMBEDDING_PROVIDER]

    @property
    def EMBEDDING_MODEL(self) -> str:
        return {"qwen": self.QWEN_EMBEDDING_MODEL, "zhipu": "embedding-3", "siliconflow": self.SILICONFLOW_EMBEDDING_MODEL}[self.EMBEDDING_PROVIDER]

    # MySQL
    MYSQL_HOST: str
    MYSQL_PORT: int
    MYSQL_USER: str
    MYSQL_PASSWORD: str
    MYSQL_DATABASE: str
    MYSQL_CHARSET: str = "utf8mb4"

    @property
    def MYSQL_DATABASE_URL(self):
        return f"mysql+asyncmy://{self.MYSQL_USER}:{self.MYSQL_PASSWORD}@{self.MYSQL_HOST}:{self.MYSQL_PORT}/{self.MYSQL_DATABASE}?charset={self.MYSQL_CHARSET}"

    # Milvus
    MILVUS_HOST: str
    MILVUS_PORT: int
    MILVUS_COLLECTION_NAME: str
    MILVUS_EMBEDDING_DIM: int = 1536

    # Neo4j
    NEO4J_URI: str
    NEO4J_USER: str
    NEO4J_PASSWORD: str

    # Redis（会话热上下文缓存）
    REDIS_HOST: str = "127.0.0.1"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0
    REDIS_PASSWORD: str = ""

    REDIS_COMMAND_CONNECTIONS: int = Field(default=100, ge=1)
    REDIS_STREAM_CONNECTIONS: int = Field(default=128, ge=1)

    # 每个 API 进程的本地容量，容量包含执行中和等待中的请求。
    CPU_WORKERS: int = Field(default=2, ge=1)
    LOCAL_JOB_CAPACITY: int = Field(default=128, ge=1)
    FORTUNE_CHART_WORKERS: int = Field(default=4, ge=1)
    FORTUNE_INTERPRET_WORKERS: int = Field(default=16, ge=1)

    # 对话防护（成本攻击）
    CHAT_GENERATION_TIMEOUT_SECONDS: float = 180  # 整轮生成上限，防上游阻塞后一直显示生成中
    CHAT_MESSAGE_MAX_LENGTH: int = 4000   # 单条消息长度上限，防超长输入刷 token 费用
    CHAT_RATE_LIMIT_PER_MINUTE: int = 20  # 每用户每分钟对话请求上限（每次对话触发多路 LLM 调用）

    # 对话上下文
    CHAT_CONTEXT_ROUNDS: int = 8          # Redis 热上下文存储窗口：保留最近几轮原文
    CHAT_CONTEXT_TTL_SECONDS: int = 7 * 24 * 3600  # 热上下文缓存 7 天
    # 上下文压缩（发给 LLM 前的整形）
    CHAT_CONTEXT_FULL_ROUNDS: int = 3     # 最近几轮保留全文，更早的截断
    CHAT_CONTEXT_TRUNCATE_CHARS: int = 400   # 较早消息截断长度
    CHAT_CONTEXT_TOKEN_BUDGET: int = 5000    # 热上下文 token 估算预算，超出从最旧整轮丢弃
    SUMMARY_SOURCE_MAX_CHARS: int = 500      # 喂给摘要器的每条消息截断长度（提取要点不需要原文，省输入 token）
    # LangSmith 可视化调试（smith.langchain.com，配了 API_KEY 才启用）
    LANGSMITH_TRACING: bool = False
    LANGSMITH_API_KEY: str = ""
    LANGSMITH_PROJECT: str = "recipe-agent"

    # 多 Agent 编排
    # 情感分析 agent：用硅基流动免费小模型，与编排分类并行跑，只调回复语气
    SENTIMENT_LLM_MODEL: str = "Qwen/Qwen2.5-7B-Instruct"
    RECIPE_CACHE_MAX_ITEMS: int = 3       # 单会话 Redis 菜谱缓存条数上限（追问复用，省重复检索）

    # 开发书籍 RAG（dev agent 的 ReAct 检索）
    DEV_BOOK_COLLECTION: str = "dev_book_chunks"  # Milvus 书摘块集合（import_pdf.py 导入）
    DEV_RAG_TOP_K: int = 3                        # 重排后最终保留的书摘块数
    DEV_CACHE_MAX_ITEMS: int = 5                  # 单会话 Redis 书摘缓存条数上限（追问复用）

    # 命理古籍 RAG：只提供带出处的解释证据，不参与四柱和分数计算
    NAMING_KNOWLEDGE_COLLECTION: str = "naming_knowledge"
    NAMING_RAG_TOP_K: int = 4
    NAMING_RAG_MIN_SCORE: float = 0.45

    # RAG 检索
    RAG_TOP_K: int = 3                    # 重排后最终保留的菜谱候选数
    RAG_SCORE_THRESHOLD: float = 0.55     # COSINE 相似度阈值，低于则不走 RAG
    RAG_RERANK_CANDIDATES: int = 20       # 重排前 over-fetch 的候选数（向量检索粗排 → rerank 精排）
    RAG_RERANK_SCORE_THRESHOLD: float = 0.3  # rerank 相关性阈值，低于则丢弃；全低于则退化为纯 LLM
    RAG_VERIFY_MAX_RETRIES: int = 3       # 常识校验不通过时的最大重查次数，仍不通过退化为纯 LLM
    RAG_VERIFY_TIMEOUT: float = 8         # 校验调用超时（秒），免费档抖动时 fail-open 放行，不阻塞主链路

settings = Settings()
