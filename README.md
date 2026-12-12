# 老绣花机花样制盘台

面向老绣花机的制盘网页：制版员共用一份上传的标准 1.44 MB FAT12 软盘镜像，
按根目录中的 8.3 原名替换至多 6 个花样文件，然后下载换入后的镜像。

老机器按**软盘目录项序号**选款、并且只能**从首簇顺读**，所以本工具：

* 只改写被选中文件对应的目录项（位置/序号不变），不新增、不删除目录项；
* 每个新文件独占一段**连续**簇，写入后其簇链在 FAT 中就是从首簇开始的连续链；
* 未选中的文件簇链与内容逐字节保持不变；
* 两份 FAT 始终写入相同内容。

## 启动

```sh
docker compose up --build
# 浏览器打开 http://localhost:8000
```

也可以不用 Docker，直接运行（仅需 Python 3.10+，无第三方依赖）：

```sh
python3 -m app.httpd          # 默认端口 8000，可用 PORT 覆盖
```

## 使用流程

1. **载入样盘**：上传标准 1.44 MB FAT12 镜像（根目录只含 8.3 普通文件）。
   载入时会完整校验；通过后建立一个制盘会话，所有改动都作用在这份共用盘上。
2. **勾选目标花样**：目录按目录项序号列出，每个花样对应一个上传框。
   选中的新文件必须与目标**同名**（8.3）；本批最多 6 个。
3. **整批换入**：只有整批都能放入才写入。空闲簇与「本批被替换文件腾出的簇」
   都可以使用。写入后逐个读回校验，并校验两份 FAT 一致，再提供下载。

下载地址：`GET /api/sessions/{session}/image`，响应头 `X-Image-SHA256` 为镜像摘要。

## 并发与拒绝规则

* 一台“共用盘”即一个会话；提交时带上看目录时得到的 `base_digest`。
* 若查看目录后本批**任一目标花样**被其他批次替换过（哪怕之后又换回原内容、
  长度与修改时间都没变），整批拒绝（`target_changed`），当前盘不变。
* 两名制版员从同一版本改**不同**花样：后提交的一批只要在当前盘上放得下就成功，
  双方改动都保留。
* 整批排不下（`no_space`）也整批拒绝，不产生任何字节改动。
* 分配算法对最多 6 个文件做精确搜索（集合划分 + 二分匹配），
  允许把“同一段连续空闲”切成前后相接的多个文件，但每个文件自身必须连续。

## 上传与请求规则

* 请求体按 `Content-Length` 收齐，上限 32 MiB；multipart 表单**流式解析**，
  边界只在行首（CRLF 之后）生效，因此花样内容里出现边界字符串也不会截断，
  各款按名读回与上传内容逐字节一致（含末尾换行）。
* 表单断尾（缺少结束边界、头部不全）或单文件超过 1 474 560 字节：
  返回 400 并说明原因，整批不改盘；未改盘时可沿用原 HTTP/1.1 连接与
  原 `base_digest` 直接重交。
* 超限文件在读取过程中即被拒绝（至多缓冲到软盘容量），其余字节只排空不落地，
  因此 2 MiB 到 30 MiB 的超限上传都不会让进程峰值内存线性增长。

## 镜像校验

载入即校验，任一失败返回 422 并给出 `code` 与中文原因，当前盘不受影响：

| code | 含义 |
| --- | --- |
| `truncated` / `bad_size` | 镜像被截断或长度不是 1 474 560 字节 |
| `bad_boot_signature` | 引导扇区 510 处不是 `55 AA` |
| `bad_bpb` | 不是标准 1.44 MB 参数（512 B/扇区、18 扇区/道…） |
| `fat_mismatch` | 两份 FAT 内容不一致 |
| `size_misreport` | 目录项声明长度超过簇链实际容量（或声明非 0 却无簇） |
| `cluster_crossover` | 同一簇被两个目录项占用 |
| `cluster_loop` | 簇链成环 |
| `cluster_out_of_range` | 簇号越界（含保留值/坏簇标记） |
| `broken_chain` | 簇链未以结束标记收尾 |
| `subdirectory` / `long_filename` | 根目录含子目录或长文件名（仅支持 8.3 普通文件） |

解析只依据镜像中实际存在的字节：目录项声明长度**从不**用于分配内存或驱动读取，
簇链长度以 BPB 给出的数据簇数为严格上限，因此反复导入虚报长度的坏盘也不会让
内存增长；异常都被接口层收敛为错误响应，同一进程可继续制盘。

## 样盘

`samples/` 下附带：

* `good.img`、`good-fragmented.img`（正常；后者空闲空间被打散）
* `bad-truncated.img`、`bad-boot-signature.img`、`bad-fat-mismatch.img`
* `bad-size-misreport.img`、`bad-cluster-crossover.img`、`bad-cluster-loop.img`、
  `bad-cluster-out-of-range.img`

重新生成：`python3 -I tools/make_samples.py`

## 测试

```sh
python3 -I -m unittest discover -s tests -v
```

覆盖镜像校验、连续分配、原子拒绝、并发（同一版本改不同花样 / 目标被改后拒绝 /
改回仍拒绝 / 同长度同时间戳仍拒绝）、HTTP 端到端、multipart 流式解析
（边界串出现在内容里、逐字节分段投递、表单断尾、超限文件、连接复用、
峰值内存不随超限文件增长）与重复坏盘导入。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/sessions` | 上传镜像（原始字节、`multipart/form-data` 或 JSON `image_base64`），返回目录与 `digest` |
| GET | `/api/sessions/{id}` | 当前目录、文件簇链、`digest` |
| POST | `/api/sessions/{id}/apply` | 提交一批替换；`base_digest` + `files[]`（JSON base64 或 multipart） |
| GET | `/api/sessions/{id}/image` | 下载当前镜像 |
| GET | `/healthz` | 健康检查 |

## 目录结构

```
app/fat12.py      镜像解析校验、簇链遍历、连续分配、原子替换
app/store.py      共用盘会话、版本历史、乐观并发检查
app/httpd.py      标准库 HTTP 服务与接口
app/static/       制盘网页前端
tools/fatimg.py   镜像构造器（样盘与测试用）
tools/make_samples.py
tests/
samples/
```
