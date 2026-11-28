# Milvus 重启后的数据验收

Milvus 2.4.13 的后台任务会清理超过 24 小时的元数据快照，但启动时用最大时间戳查询仍读取快照目录。这会导致原始元数据、向量文件仍在，集合却不可见。2.4.14 修复了最大时间戳读取，直接获取最新元数据。

官方依据：[2.4.13 实现](https://github.com/milvus-io/milvus/blob/v2.4.13/internal/metastore/kv/rootcoord/suffix_snapshot.go)、[2.4.14 修复](https://github.com/milvus-io/milvus/blob/v2.4.14/internal/metastore/kv/rootcoord/suffix_snapshot.go)。

生产环境禁止自动创建缺失业务集合。遇到空集合或集合消失，先核对 etcd 元数据、MinIO 对象和原挂载目录，不删除集合、不重新初始化数据卷、不立即重新导入覆盖。

修复或升级只调整确认过的 Milvus 服务，保留 etcd、MinIO、持久化挂载及日志上限。已有同名空集合需先核对 ID、确认零行，再通过官方接口改名保留，避免遮蔽旧数据。历史同名集合应保留并核对实际解析到的集合 ID。

验收必须包含：

1. 记录菜谱、开发书籍、起名集合的 ID、行数、加载状态。
2. 执行真实查询和向量检索，核对书籍来源与菜谱内容。
3. 在获批的维护窗口重启 Milvus，再次核对 ID、行数和检索结果。
4. 核对应用 `/health` 和高考 MySQL 表行数；Milvus 正常不能代替业务数据检查。
5. 检查容器日志上限和磁盘余量。日志轮转只限制运行日志，不限制正常增长的业务数据。
