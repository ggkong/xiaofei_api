# 按容量循环保留对话

此运维任务与现有定制镜像兼容，不调用模型，也不修改成员、密钥、关键词配置或 Windows 设备。启用后，服务器归档改为容量受限的滚动保留，旧记录可能被永久删除；已有的 Windows 本地副本不受影响。`retention_days=0` 仅表示不按固定天数到期，独立的本任务仍会按容量删除。原页面的“永久留存”标签未包含此运维策略，判断策略应以本配置与执行记录为准。

示例默认关闭。生产启用必须基于用户允许删除旧记录的授权。没有设置就不主动删除。

- 每 5 分钟检查。归档活跃数据超过 12 GiB，或文件系统可用空间低于 3 GiB 时触发。
- 按 `created_at,id` 从最早记录开始，默认每事务最多 25 条；一次最多 200 次尝试。容量降低至 10 GiB，或已低于 12 GiB 且磁盘可用空间达到 4 GiB 时停止。
- 最近 7 天、已迁移至电脑的索引和下载中的内容受到保护。若这些保护项占满容量，任务会停止，不突破保护范围。
- 删除对话后只删除没有任何剩余记录引用的内容块，遵守当前捕获/压缩/SSH 同步共用的 advisory lock；下载内容的 2 小时保留锁有效。并发繁忙时最多等待 250 毫秒，整个删除事务最多 1.5 秒，单条语句最多 1 秒；超时整批回滚、缩小批次后再尝试，为两秒内的新记录写入留出时间。
- 删除后执行普通 `VACUUM ANALYZE`，数据库可复用释放的容量。`df` 不一定同步变大；不做需要额外整表空间的 `VACUUM FULL`。活跃数据达到目标后，不会因其他文件占满磁盘而继续无止境删除对话。
- 文件系统不足 512 MiB 时拒绝开始删除，以免 WAL 写入失败；应先清理可重建缓存或扩容。运行中低于 768 MiB 则停止追加删除。

活跃容量按已存储压缩列大小（对话请求/回复、共享块的 payload/search_text，加固定每行开销）计算。索引、死元组和数据库文件高水位另计，`allocated_bytes` 同时显示实际表文件占用。最近一次执行只记录数量、时间、字节数，不记录消息正文和密钥。

安装位置：

```sh
install -m 0700 retention.py /usr/local/libexec/sub2api-archive-retention.py
install -d -m 0700 /opt/sub2api/maintenance/archive-retention
install -m 0600 config.example.json /etc/sub2api-archive-retention.json
# 核对配置后，按用户授权将 enabled 改为 true。
python3 /usr/local/libexec/sub2api-archive-retention.py --dry-run
install -m 0644 sub2api-archive-retention.service sub2api-archive-retention.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now sub2api-archive-retention.timer
systemctl start sub2api-archive-retention.service
```

暂停：`systemctl disable --now sub2api-archive-retention.timer`，并将配置 `enabled` 改回 false。已删除的记录只能从已有备份或电脑归档中找回。不要为同盘清理重复生成大体积数据库备份。

验证：

```sh
python3 -m unittest discover -s deploy/archive-retention -p 'test_retention.py'
# PostgreSQL 回归仅允许名为 archive_retention_test_* 的独立测试数据库。
ARCHIVE_RETENTION_TEST_DATABASE=archive_retention_test_ci python3 -m unittest discover -s deploy/archive-retention -p 'test_retention.py'
```
