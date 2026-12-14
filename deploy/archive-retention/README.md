# 按容量循环保留对话

此运维任务与现有定制镜像兼容，不调用模型，也不修改成员、密钥、关键词配置或 Windows 设备。启用后，服务器归档改为容量受限的滚动保留，旧记录可能被永久删除；已有的 Windows 本地副本不受影响。`retention_days=0` 仅表示不按固定天数到期，独立的本任务仍会按容量删除。原页面的“永久留存”标签未包含此运维策略，判断策略应以本配置与执行记录为准。

示例默认关闭。生产启用必须基于用户允许删除旧记录的授权。没有设置就不主动删除。

- 每 5 分钟检查。归档活跃数据超过 12 GiB，或文件系统可用空间低于 3 GiB 时触发。
- 按 `created_at,id` 从最早记录开始，默认每事务最多 25 条；一次最多 200 次尝试。容量降低至 10 GiB，或已低于 12 GiB 且磁盘可用空间达到 4 GiB 时停止。
- 最近 7 天、已迁移至电脑的索引和下载中的内容受到保护。若这些保护项占满容量，任务会停止，不突破保护范围。
- 对话删除与内容块 hash 入队在同一事务完成，使用捕获/同步共用的共享 advisory lock，随后用独立小事务处理持久化的 `conversation_archive_capacity_gc` 队列。默认每次检查 32 个 hash，崩溃或超时后能续跑，不会因某条对话引用数千块而卡住。该新增小表不参与模型调用或成员配置。
- 回收内容块时取得独占 advisory lock，重新检查没有任何保留记录引用该块后才删除。下载中的块遵守 2 小时保护。繁忙时最多等锁 250 毫秒，事务最多 1.5 秒、单条语句最多 1 秒；超时回滚、缩小批次后再试，给新记录的两秒保存时限留出时间。无论是否继续删旧记录，已提交的回收队列都会继续处理。
- 删除后执行普通 `VACUUM ANALYZE`，只对 ID/时间等小列收集统计，数据库可复用释放的容量。`df` 不一定同步变大；不做需要额外整表空间的 `VACUUM FULL`。活跃数据达到目标后，不会因其他文件占满磁盘而继续无止境删除对话。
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
