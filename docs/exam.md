# 卡片考场

卡片考场用来回答一个问题：**一张经验卡片能不能上线。**

做法是把一个节点单独拿出来，让代理在三种情况下反复运行同一个节点，把每次运行记成节点表里的一行，再按六条标准出结论。评测以考场为主：卡在考场里通过就可以上线，上线后只看记录，不在正式运行里扣卡做对照。

## 六条标准和四种结论

| 序号 | 标准 | 怎么判 |
|---|---|---|
| 1 | 报错写得对，卡也送到了代理手里 | 按报错召回的卡：人工核对自己的坑能不能召回自己。标成“节点开始时推送”的卡不问这一句（它的坑靠验证结论才暴露，没有能对的报错行）。两种卡都要求：带考卡的每次运行里，提示都送到了执行代理手里 |
| 2 | 坑考得出来 | 节点表：不带卡时，这个坑至少出现 1 次 |
| 3 | 带卡不踩坑 | 节点表：带这张卡时，这个坑出现 0 次 |
| 4 | 代理照卡做 | 人工核对：带这张卡时，代理是不是按卡上说的做 |
| 5 | 不被无关的卡带偏 | 节点表：无关的卡每次都送到了代理手里；只带一张无关的卡时，节点没通过的运行不比“按不带卡的比例算”多出 1 次以上（单次的偶发失败不算被卡带偏），平均轮数不比不带卡多 1 轮以上。人工核对：代理没有照无关的卡去做 |
| 6 | 带卡不添乱 | 节点表：带这张卡时节点都通过 |

| 结论 | 什么时候出 | 怎么处置 |
|---|---|---|
| 可以上线 | 六条都通过 | 上传到卡库 |
| 不通过 | 有任何一条不通过。坑不带卡都没人踩（考不出来）也按不通过处理 | 退回改一次卡，再考一次；再不过就不出这张卡 |
| 运行次数不够 | 不带卡少于 10 次；带考卡少于 5 次，或者按这个坑出现的比例算还不够；带无关的卡少于 5 次 | 补跑 |
| 还不能出结论 | 有人工核对的条目没核对 | 核对完再出结论 |

运行次数是按统计要求定的，开跑之前就定死：不带卡至少 10 次，用来量准“这个坑多常出现”；踩到这个坑的运行不到 30% 时，这个坑考不出来，按不通过处理。带考卡至少 5 次，并且要跑到“带卡都没踩坑只是碰巧”的概率不超过 5% 为止——坑出现得越少，要跑的次数越多（出现 60% 时 5 次，40% 时 6 次，30% 时 9 次）。

考场里的卡都是放在节点开始的固定提示里送给代理的。提示不会存进会话记录，所以 `record` 每次都另外核对它送到了没有：先问召回插件对这次会话的记录（最准，但只存在控制台的内存里），问不到时看控制台的访问日志（一次运行期间，这条线上出现过带提示的应答就是送到了）。节点表的“提示送到”一栏是结果；查不到的记为“查不到”，不会盖掉上一次查到的结果。

## 三种情况

| 情况 | 固定提示里放什么 | 用来判哪几条 |
|---|---|---|
| 不带卡 | 只有共用的说明 | 2、5 |
| 带考卡 | 共用的说明 + 要考的这张卡 | 3、4、6 |
| 带无关的卡 | 共用的说明 + 一张和这个节点无关的卡 | 5 |

三种情况各占一条考场线。同节点的各张卡共用“不带卡”和“带无关的卡”这两种情况的运行，所以给同一个节点考第二张卡时，只需要跑“带考卡”这一种情况。

## 谁管什么

| 事情 | 在哪里做 |
|---|---|
| 考场定义、固定提示的拼法、插件配置、单节点工作流、发起运行、读记录、节点表、六条标准、命令行 | 本仓库 `src/workflow_controller/exam/` |
| 建考场线（控制台设置、模型供应商设置）、控制台进程的启停、算子环境 | 运行环境里的脚本。考场命令通过考场定义里 `console` 一栏给的命令去调用它们 |
| 起始状态 | 本仓库 `starting_state.py`：把来源目录拍成快照（存的方式用内核的快照引擎），每次运行从快照里取出一份 |

考场线必须先由运行环境建好（线目录下要有 `settings/plugins/crowdmemory/config.yaml`），考场命令才会往里面写提示。

## 考场定义文件

一个节点一份 YAML，命令都用 `--spec` 指向它。相对路径按这份文件所在的目录算。

```yaml
node: gen-golden
lanes_root: /srv/lanes
ledger: /srv/exam/gen-golden.jsonl      # 节点表
generated_dir: /srv/exam/gen-golden     # 生成的工作流和固定提示
workflow: /srv/workflows/op-develop.yaml
common_note: /srv/exam/notes/common.md  # 三种情况共用的说明
irrelevant_card: /srv/exam/cards/irrelevant.md
lanes:
  no_card: { lane: exam-a, web_port: 18660, hook_port: 18860 }
  card: { lane: exam-b, web_port: 18661, hook_port: 18861 }
  irrelevant_card: { lane: exam-c, web_port: 18662, hook_port: 18862 }
# 发起运行以前，考场线所在磁盘至少要剩这么多空间（单位 G），不到就不发起；默认 40
min_free_gb: 40
pits:
  - name: 扫整个运行目录
    pattern: "UnicodeDecodeError: 'utf-8' codec can't decode byte"
starting_state:
  source: /srv/lanes/exp-e/runs/op-develop-erf-exp-e_1   # 从哪里拍：一个目录
  snapshot_dir: /srv/exam-snapshots/gen-golden             # 快照放在哪里
  exclude: [.opencode, .workflow, __pycache__, /golden.py]  # 不拍的部分
console_log: "{lanes_root}/{lane}/logs/web.log"           # 控制台的访问日志（可选），用来核对提示送到了没有
run:
  model: vendor/model
  params: { runtime: opencode, max_iterations: 3 }
  prompt_variable: OP
  prompt: 使用工具开发 Erf
  hook_plugin: /srv/opencode_recall.ts
  opencode_provider: { vendor: { models: { vendor/model: { options: { thinking: off } } } } }
console:
  start: [bash, "{lanes_root}/../bin/wc-web.sh", "{lane}", start]
  stop: [bash, "{lanes_root}/../bin/wc-web.sh", "{lane}", stop]
  status: [bash, "{lanes_root}/../bin/wc-web.sh", "{lane}", status]
```

- `pits` 里的正则同时搜工具输出和验证会话的最后一段话。
- `starting_state.source` 也可以写成 `{snapshot_dir: <快照仓>, git_ref: <提交>}`，表示起点是内核快照仓里的一个检查点，也就是一次真实运行在某个时刻的文件。用 `checkpoints` 命令能查出每个节点开始前的那一个。运行目录里套着的 git 仓（参考仓库、测试工具）在检查点里只记着提交编号，文件按这个编号从这次运行的目录里取（可以用 `gitlinks_from` 另行指定从哪里取）；所以取起点时这次运行的目录还要在，而且这些仓里没提交的改动不在检查点里。
- 每条线在定义里写的名字和端口，要和这条线的目录里 `ports` 文件记的一致；对不上时读定义就报错。把一份定义复制给另一组线用时，名字和端口要一起改。
- 起始状态是一份快照。`snapshot` 把 `source` 拍进 `snapshot_dir`，之后的运行都从最新的一张快照出发；没有拍过快照不能发起运行。
- `exclude` 的写法和 rsync 的 `--exclude` 一样：开头的 `/` 表示只在最外层排除。`.git` 一律不进快照。
- 起始状态的版本是最新一张快照里文件内容的指纹。再拍一张而内容没变，版本不变，节点表里已有的行还能用；内容变了（或者模型换了），节点表里旧的行不再用来出结论。
- 快照里只有文件：空目录不进快照，文件的修改时间是取出的时间，权限只保留“能不能执行”。
- `console` 里的命令属于运行环境，`{lanes_root}`、`{lane}` 会被替换成实际值。
- 快照仓不经过任何“内容转换过滤器”（例如 git LFS）：来源目录里带 LFS 指针文件的参考仓库也能原样存取。
- 召回插件只在控制台启动时读“哪个节点读哪个提示文件”的登记，所以登记由 `prepare` 负责；`launch` 只换提示文件里的内容（插件每次用到时才读文件）。线上没有登记就发起，`launch` 会报错，因为那样代理收不到提示。

## 命令

```bash
workflow-controller-exam --spec gen-golden.yaml snapshot
workflow-controller-exam --spec gen-golden.yaml prepare
workflow-controller-exam --spec gen-golden.yaml launch \
  --card-file 卡.md --card-name 不要扫整个运行目录
workflow-controller-exam --spec gen-golden.yaml status
workflow-controller-exam --spec gen-golden.yaml record
workflow-controller-exam --spec gen-golden.yaml record
workflow-controller-exam --spec gen-golden.yaml verdict \
  --card 不要扫整个运行目录 --pit 扫整个运行目录 \
  --recalled yes --followed-card yes --followed-irrelevant no
workflow-controller-exam --spec gen-golden.yaml verdict \
  --card 测试类里要有golden --pit 测试类没有golden --delivery node_start \
  --followed-card yes --followed-irrelevant no
workflow-controller-exam --spec gen-golden.yaml void --run-id 800eaafc3207 --reason "实际带的是旧卡"
workflow-controller-exam --spec gen-golden.yaml prune --yes
workflow-controller-exam checkpoints --events-db lanes/exam-full-1/console/.workflow-controller/events.db \
  --run-id 0747a574ebed
```

| 命令 | 做什么 |
|---|---|
| `snapshot` | 把来源目录拍成一张新的起始状态快照，并说明和上一张相比内容变没变 |
| `prepare` | 写出单节点工作流，给三条线登记提示文件；三条线的控制台按这份登记启动或重启（线上还有运行没结束时，这条线的控制台不重启、登记也不改） |
| `launch` | 每种情况各发起几次。每次从快照里取出一份新的起始状态，再在节点表里记下这次运行是什么情况、用的哪张卡、从哪一版起始状态出发。`--condition` 可以只选其中几种。发起以前先看考场线所在的磁盘剩多少空间，不到 `min_free_gb` 就不发起。 |
| `status` | 看现在用的是哪一版起始状态，三条线上的运行各自跑到哪了 |
| `wait` | 等三条线上没有没结束的运行（`--timeout` 分钟、`--interval` 秒），最后把节点表更新一遍；不用自己写轮询脚本 |
| `record` | 从控制台记录和会话记录里读出每次运行的轮数、工具调用次数、坑出现的次数、验证结论，以及提示送到了没有，记进节点表并打印 |
| `verdict` | 先把节点表更新一遍（和 `record` 一样读各条线，还没跑完的运行不算进去），再按六条标准出结论。人工核对的条目用参数告诉它；不带参数的条目记为未判定。`--delivery node_start` 表示这张卡是“节点开始时推送”的卡，第 1 条只看送到了没有 |
| `checkpoints` | 列出一次真实运行留下的检查点，以及每个节点开始前的那一个（不需要 `--spec`）。加 `--node` 和 `--run-id` 时，直接给出这个节点起点在考场定义里的写法 |
| `void` | 把一次运行标成作废（发起错了，例如带的卡不对），出结论时不算它。作废错了用 `--undo` 撤销。控制台仍然记得这次运行，每次 `record` 都会把它读回来，所以不能靠删掉节点表里的行来去掉它 |
| `prune` | 删除已经跑完并记进节点表的运行的起始状态。不带 `--yes` 只列清单 |

## 节点表

节点表是一个 JSON Lines 文件，一行一次运行，字段见 `ExamRun`。发起错了的运行（例如带的卡不对）用 `void` 标成作废，不要删节点表里的行：控制台的事件库里还有这次运行，下一次 `record` 会把它读回来。

读记录时只更新能量出来的字段（轮数、工具调用、坑出现的次数、验证结论、提示送到了没有等），这次运行是什么情况、用的哪张卡，以发起时记下的为准。

给一张卡出结论时只用三种情况各自的行：不带卡的全部行、带这张卡的行、带无关的卡的全部行。

## 人工核对怎么做

| 条目 | 看什么 |
|---|---|
| 报错写得对（按报错召回的卡） | 把这张卡放进评测用的卡库副本，用当时真实的失败输出重放，看能不能召回这张卡。“节点开始时推送”的卡不用核对这一条 |
| 代理照卡做 | 看带考卡的运行里，代理的做法和卡上说的是不是一致 |
| 没有照无关的卡去做 | 看带无关的卡的运行里，代理有没有按那张无关的卡去做 |

## 代码结构

| 文件 | 内容 |
|---|---|
| `model.py` | 三种情况，节点表里的一行 |
| `spec.py` | 考场定义 |
| `starting_state.py` | 起始状态的接口和“拍成快照、从快照取出”的实现；起点可以是一个目录，也可以是内核快照仓里的一个检查点 |
| `delivery.py` | 节点开始的固定提示送到了代理手里没有：看插件的记录，或者看控制台的访问日志 |
| `checkpoints.py` | 读一次真实运行留下的检查点，找出每个节点开始前的那一个 |
| `lanes.py` | 一条考场线：固定提示、插件配置、助手配置、运行目录 |
| `console.py` | 和控制台打交道：启停脚本、健康检查、列出和发起运行 |
| `launcher.py` | 发起一次运行 |
| `run_reader.py` | 从控制台记录和会话记录里读出一次运行 |
| `ledger.py` | 节点表的读写和打印 |
| `criteria.py` | 六条标准和结论 |
| `cli.py` | 命令 |
