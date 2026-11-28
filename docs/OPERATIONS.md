# 运行日志维护

## 日志上限

`docker-compose.yml` 为全部六个依赖服务配置 `json-file` 驱动，`max-size: "20m"`、`max-file: "3"`、`compress: "true"`。每个容器保留约 60 MB 的轮转日志，压缩通常进一步减少占用。限制的是标准输出和标准错误日志，不包含应用自行写入的数据文件或其他日志目录。

## 已有部署如何生效

Docker 日志选项在创建容器时确定。只修改 Compose 文件或执行 `docker restart` 不会更新现有容器的日志选项。维护前先核对 Compose 文件、容器实际镜像和持久化挂载；配置存在偏差时先解决偏差，不直接覆盖。

经生产维护授权后，对指定服务使用以下命令，保留已有镜像和数据挂载：

```sh
docker compose up -d --no-deps --force-recreate --pull never milvus
```

其他服务采用同样方式逐个处理，并检查各自健康状态。重建会短暂中断对应服务；不得使用 `down -v`、卷清理、数据目录删除或数据库重新初始化。出现异常时保留数据目录，恢复原配置后再恢复服务。

核验生效选项：

```sh
docker inspect --format '{{json .HostConfig.LogConfig}}' milvus-standalone
df -h /
```

## 容量检查

发布前检查系统盘可用空间，保留至少 1 GiB 供回滚文件和服务启动使用。日常监测磁盘使用率，达到 80% 时排查增长来源；运行日志、镜像、业务数据和上传文件应分别统计。日志轮转只能约束容器运行日志，不能限制正常增长的数据库和上传文件。不要将删除业务数据作为自动释放空间的手段。

Docker 官方说明：https://docs.docker.com/engine/logging/drivers/json-file/
