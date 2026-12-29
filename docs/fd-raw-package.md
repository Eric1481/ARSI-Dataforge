# 用 DataForge 封存 ai-fault-diagnose 的原始日志题包

`data_designer.pipelines.fault_diagnosis` 生成 `afd-raw-v1` 场景预览包。适用于 FD 原始目录附件和 `fd_summary_exact` 评分。它复用 DataForge 的指纹、确定性 ZIP、受限读取和原子发布功能，保留 worker 文件字节。它不经过 faultsrc 白盒合成与质量门，也不直接启动 Gym 或模型。

## 运行

建议使用 Python 3.11 或更高版本及已安装 DataForge 依赖的环境。以下 PowerShell 命令在 DataForge 仓库根目录执行。将变量换成实际目录，输出目录必须是输入之外的新路径。`--afd-root` 指向可信的 AFD 源码检出，程序会导入其中的 `eval.run_evaluation.load_dataset` 做业务校验。数据目录不能代替源码目录。

```powershell
$afd = (Resolve-Path ../ai-fault-diagnose).Path
$dataset = Join-Path $afd 'reports/fd-benchmark-input'
$out = Join-Path $PWD 'data/releases/fd-preview'
python -m data_designer.pipelines.fault_diagnosis --afd-root $afd --dataset $dataset --release-dir $out --seed 42
```

- 题包应含 `public/candidates.jsonl`、`public/<id>/worker-N/...` 和 `private/evaluation.jsonl`。仅接收 `fd_fault_library` 的 `raw` 自动题包，`file` 须等于题号，保留所有文件的相对路径。旧 ZIP 附件、仅模式清单或混合 3MS 数据需先重新生成 FD 专项题包。
- 默认按 seed 和唯一 `group_id` 的摘要排序，验证与保留各取约 20%（至少一题），其余用于搜索。没有按故障模式分层。固定正式分区时以 `--split-plan <文件>` 替代 `--seed 42`，提供含 `search_train`、`validation`、`holdout` 三个非空 ID 数组的 JSON，要求无重叠且完整覆盖。
- 只有一两题时，以 `--smoke` 替代 `--seed 42`。全部进入搜索集，清单标记 `smoke_only=true`，不可用于候选选择或晋升。
- 当前在内存中构包。最多 10,000 个 ZIP 成员（含 3 个元数据文件），每项最多 64 MiB，压缩前和压缩后各最多 256 MiB。超过限制时停止。按独立事故和已冻结分区拆分后再构建，不得把同一事故分到不同集合。

## 交付和验证

输出包括 `package.zip`、`release.json`、`oracle.jsonl`、`oracle.pin.json`、`quality_report.json` 和 `data_card.md`。公共写入器还会生成展开的 `package/` 供本地检查。ZIP 内含以下内容。

```text
manifest.json
tasks.jsonl             # 每行 task_id、goal、file
audit/split_plan.json
evidence/<task_id>/worker-N/...   # 原文件，含二进制
```

在 Curator 根目录执行 `python -m ascendbench launch preflight --package "$out"` 和 `python -m ascendbench launch plan --package "$out" --json`。这些命令校验发布身份、摘要和启动计划。还需由场景消费者验证任务与 Oracle 逐行对应，并检查附件恢复后的 AFD 输入摘要。使用 `release.json.dataset_version` 绑定 ZIP 和 Oracle，实验另固定评分器和工具版本。

完整目录含保留题和私有答案。仅评测宿主可访问。发布前另行审查日志敏感信息、授权范围、专项分布、泄题与正反例评分。质量报告仅记录结构检查，不代表业务验收通过。

测试命令为 `python -m pytest -q tests/test_fault_diagnosis.py`。默认从相邻的 ai-fault-diagnose 检出生成合成数据，也可设置 `AFD_ROOT`。未找到该仓库会跳过产品集成用例。
