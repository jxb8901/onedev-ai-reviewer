# OAR 0.2.0 基礎知識庫建設及驗收參考指南（RC2 更新）

**文件版本：2.1（RC2 / #77 大寫 Rule ID）| 適用：RC2 / #51 人工驗收**

本指南補充正式驗收，不取代 #51。所有規則為通用建議初稿，不代表銀行正式政策。OAR 不自動建立或修改知識庫，不執行 Shell、靜態分析或任意源碼讀取。以可見證據判斷缺陷；交易正確性、安全、可靠性優先於風格。以下每個代碼區塊均為完整文件，除明確標記的配置合併片段外可直接複製。先在獨立測試目錄建立，勿覆蓋正式知識庫。

## 1. 初始範圍及目錄

| Skill | 預設類型 | 規則數 |
|---|---|---:|
| general-review | Mandatory | 10 |
| secure-coding | Mandatory | 10 |
| production-readiness | Mandatory | 10 |
| java-core | Optional | 12 |
| java-concurrency | Optional | 10 |
| ibm-mq | Optional | 12 |
| sql-db2 | Optional | 14 |
| linux-shell | Optional | 14 |
| 合計 | | 92 |

```bash
cd /fpp/oar/config || exit 1
mkdir -p profiles skills/{general-review,secure-coding,production-readiness,java-core,java-concurrency,ibm-mq,sql-db2,linux-shell}
mkdir -p skills/ibm-mq/references
```

每個 Skill 目錄含 SKILL.md、skill.json；根目錄只放 Skill 目錄及可選 README.md，不允許 symlink 或執行資產。管理員維護，Review 帳號只讀。內部規範另設可信 root，不提交公開 repo。

### v1 遷移

保留 GEN-001..008、SEC-001..006、CON-001..006、MQ-001..006 的原有語義；因此本版編號與早期提案順序不同。java-security 改名 secure-coding；db2-transaction 改名 sql-db2，舊 DB-001..006 對應 SQL-002、SQL-003/004、SQL-001、SQL-014、SQL-007/008/011、SQL-004/011。舊報告仍使用原 ID；如需嚴格兼容舊引用，保留原 v1 知識庫獨立 root/profile，不同版本不可混載。此版 92 條不包含重複的 DB 舊 ID。遷移前備份並更新 Profile；不要將舊目錄留在新 root。

### RC2 大寫 Rule ID（#77）

自 RC2 起 Rule ID 接受 `[A-Za-z][A-Za-z0-9_-]{0,63}`，本指南的 92 條規則已改用慣例大寫 ID（`GEN-001`、`SEC-001`、`OPS-001`、`JAVA-001`、`CON-001`、`MQ-001`、`SQL-001`、`SH-001` 等）。既有小寫 ID 仍然合法、無須改名；OAR 永不自動正規化大小寫，引用必須與宣告完全一致（case-sensitive）。同一知識庫內僅大小寫不同的 ID（例如 `SQL-001` 與 `sql-001`）會被拒絕。已部署知識庫不會被自動改寫：如採用本版大寫 ID，須同步更新 skill.json 宣告、SKILL.md 標題及任何引用，並在獨立 root/profile 驗證後才切換；舊版（RC1）不接受大寫 ID，降級前須回復小寫知識庫。

## 2. 完整 Skill 文件

### 2.1 general-review

`skills/general-review/skill.json`

```json
{
  "id": "general-review",
  "description": "通用代碼評審評審規則",
  "tags": [
    "general",
    "reliability"
  ],
  "rule_ids": [
    "GEN-001",
    "GEN-002",
    "GEN-003",
    "GEN-004",
    "GEN-005",
    "GEN-006",
    "GEN-007",
    "GEN-008",
    "GEN-009",
    "GEN-010"
  ]
}
```

`skills/general-review/SKILL.md`

```markdown
# 通用代碼評審

只報告有可見證據的缺陷；說明觸發條件、影響及修正方向。依實際版本、架構及資源所有權判斷；上下文不足列為限制，不捏造證據。Severity 依實際影響，不由規則 ID 固定決定。

## GEN-001 — 異常處理
檢查捕獲後的返回值、狀態及 cause；不得吞掉異常而報成功。已完成補償或明確返回錯誤可接受。

## GEN-002 — 資源釋放
檢查正常、異常及取消路徑的資源所有權與釋放；框架管理資源不應重複關閉。

## GEN-003 — 輸入驗證
在信任邊界檢查 null、格式、長度、數值範圍及業務約束；已由可信上游驗證者不重複要求。

## GEN-004 — 超時控制
檢查外部 I/O、等待及整體期限；區分連接與讀取超時，避免無限阻塞。

## GEN-005 — 重試及冪等性
檢查重試上限、退避、未知結果及重複副作用；不可盲目重試非冪等操作。

## GEN-006 — 日誌及診斷
保留錯誤原因及必要關聯信息，避免敏感資料及重複日誌；不要求每層都記錄。

## GEN-007 — 向後兼容
檢查 API、配置、序列化及數據結構的既有使用者；有明確遷移方案的破壞性變更另行評估。

## GEN-008 — 評審證據
指出變更位置、觸發條件及影響；缺少上下文時說明限制，不將推測當缺陷。

## GEN-009 — 功能正確性
檢查邊界、狀態轉移、業務不變量及錯誤分支；不假定未提供的業務規則。

## GEN-010 — 複雜度與測試
檢查不必要抽象、重複邏輯及正常、異常、邊界、回歸測試；不以格式偏好作重大缺陷。
```

### 2.2 secure-coding

`skills/secure-coding/skill.json`

```json
{
  "id": "secure-coding",
  "description": "通用安全評審規則",
  "tags": [
    "security"
  ],
  "rule_ids": [
    "SEC-001",
    "SEC-002",
    "SEC-003",
    "SEC-004",
    "SEC-005",
    "SEC-006",
    "SEC-007",
    "SEC-008",
    "SEC-009",
    "SEC-010"
  ]
}
```

`skills/secure-coding/SKILL.md`

```markdown
# 通用安全

只報告有可見證據的缺陷；說明觸發條件、影響及修正方向。依實際版本、架構及資源所有權判斷；上下文不足列為限制，不捏造證據。Severity 依實際影響，不由規則 ID 固定決定。

## SEC-001 — 身份與授權
服務端驗證身份及資源級授權；不信任客戶端權限或用戶 ID。

## SEC-002 — 注入防護
SQL 使用參數綁定；命令使用參數陣列，動態識別符採允許清單；不拼接不可信輸入。

## SEC-003 — 敏感資料
避免硬編碼憑證；日誌、回應、錯誤及配置不得洩露密碼、Token 或客戶資料。

## SEC-004 — 密碼學與 TLS
採批准算法及證書、主機名驗證；不以關閉驗證解決連接問題。

## SEC-005 — 交易完整性
驗證金額、幣種、交易 ID、重放防護及狀態；不信任未驗證的外部狀態。

## SEC-006 — 不可信內容
限制反序列化類型、文件路徑及外部 URL；檢查信任邊界及輸入大小。

## SEC-007 — 最小權限
限制服務帳號、文件、DB、MQ 權限；區分讀寫及管理操作，避免不必要特權。

## SEC-008 — 文件安全
檢查 traversal、symlink、競爭條件、權限及上傳大小；不能只靠字串前綴判斷路徑安全。

## SEC-009 — 外部請求
檢查 SSRF、重定向、目的地允許清單及 DNS 變化；根據實際信任邊界判斷。

## SEC-010 — 依賴安全
檢查新增依賴的來源、版本及已知漏洞證據；無掃描結果時不得捏造 CVE。
```

### 2.3 production-readiness

`skills/production-readiness/skill.json`

```json
{
  "id": "production-readiness",
  "description": "生產運維評審規則",
  "tags": [
    "operations",
    "reliability"
  ],
  "rule_ids": [
    "OPS-001",
    "OPS-002",
    "OPS-003",
    "OPS-004",
    "OPS-005",
    "OPS-006",
    "OPS-007",
    "OPS-008",
    "OPS-009",
    "OPS-010"
  ]
}
```

`skills/production-readiness/SKILL.md`

```markdown
# 生產運維

只報告有可見證據的缺陷；說明觸發條件、影響及修正方向。依實際版本、架構及資源所有權判斷；上下文不足列為限制，不捏造證據。Severity 依實際影響，不由規則 ID 固定決定。

## OPS-001 — 診斷信息
保留原始 cause、必要 stack trace 及操作上下文；敏感內容須遮罩。

## OPS-002 — 交易追蹤
跨服務及異步流程保留 correlation ID；避免以客戶敏感資料作識別。

## OPS-003 — 監控指標
覆蓋成功率、錯誤、延遲及飽和度；避免無界 label cardinality。

## OPS-004 — 資源上限
檢查內存、磁盤、隊列、線程及輸入大小上限；說明可觸發的耗盡路徑。

## OPS-005 — Graceful Shutdown
停止接收新工作、處理或安全取消在途工作、釋放資源；設合理期限。

## OPS-006 — 配置管理
驗證配置、環境隔離、安全默認值及錯誤提示；不可靜默回退到不安全配置。

## OPS-007 — 故障恢復
檢查重啟、重跑、部分成功、未知結果及恢復點；避免遺失或重複業務操作。

## OPS-008 — 部署兼容
檢查 rolling upgrade、混合版本、schema 遷移及回退；不可假定所有節點同步更新。

## OPS-009 — 日誌管理
檢查 rotation、容量、保留與磁盤滿處理；已有平台治理時不要求應用重複實現。

## OPS-010 — 時間處理
明確時區及業務日；耗時使用單調時鐘，考慮時鐘偏差與夏令時間。
```

### 2.4 java-core

`skills/java-core/skill.json`

```json
{
  "id": "java-core",
  "description": "Java 開發評審規則",
  "tags": [
    "java"
  ],
  "rule_ids": [
    "JAVA-001",
    "JAVA-002",
    "JAVA-003",
    "JAVA-004",
    "JAVA-005",
    "JAVA-006",
    "JAVA-007",
    "JAVA-008",
    "JAVA-009",
    "JAVA-010",
    "JAVA-011",
    "JAVA-012"
  ],
  "match": {
    "paths": [
      "*.java"
    ]
  }
}
```

`skills/java-core/SKILL.md`

```markdown
# Java 開發

只報告有可見證據的缺陷；說明觸發條件、影響及修正方向。依實際版本、架構及資源所有權判斷；上下文不足列為限制，不捏造證據。Severity 依實際影響，不由規則 ID 固定決定。

## JAVA-001 — Null Safety
檢查 nullable 返回值、拆箱及 Optional.get；有明確非空契約時不盲目加判斷。

## JAVA-002 — 數值精度
金額採 BigDecimal 或明確最小貨幣單位整數；檢查 rounding、scale、溢出及 compareTo 語義。

## JAVA-003 — 異常處理
保留 cause、適當異常類型及 rollback 語義；已合理處理的 catch 不必重新拋出。

## JAVA-004 — 資源生命週期
對自有 AutoCloseable 優先 try-with-resources；框架所有權資源遵循其契約。

## JAVA-005 — equals/hashCode
檢查相等契約、hash 一致性及可變集合鍵；避免身份與業務相等混淆。

## JAVA-006 — 可變對象
檢查共享可變狀態、 defensive copy 及集合暴露；不要求所有對象不可變。

## JAVA-007 — 集合
檢查集合選型、迭代修改、重複鍵及順序假設；按實際數據規模判斷。

## JAVA-008 — 日期時間
使用合適 java.time 類型或兼容舊版本方案；明確時區、業務日及格式。

## JAVA-009 — 字符編碼
外部文件、消息及協議明確 Charset、Locale；避免依賴平台默認。

## JAVA-010 — 外部 I/O
檢查連接、讀取、整體期限及資源關閉；區分重試與超時責任。

## JAVA-011 — 性能
檢查 N+1 I/O、無界集合、重複計算及大對象；沒有測量時只描述風險。

## JAVA-012 — API 設計
明確契約、返回值、錯誤、副作用及兼容性；不為風格偏好引入額外抽象。
```

### 2.5 java-concurrency

`skills/java-concurrency/skill.json`

```json
{
  "id": "java-concurrency",
  "description": "Java 併發評審規則",
  "tags": [
    "java",
    "concurrency"
  ],
  "rule_ids": [
    "CON-001",
    "CON-002",
    "CON-003",
    "CON-004",
    "CON-005",
    "CON-006",
    "CON-007",
    "CON-008",
    "CON-009",
    "CON-010"
  ],
  "match": {
    "paths": [
      "*.java"
    ],
    "imports": [
      "java.util.concurrent"
    ]
  }
}
```

`skills/java-concurrency/SKILL.md`

```markdown
# Java 併發

只報告有可見證據的缺陷；說明觸發條件、影響及修正方向。依實際版本、架構及資源所有權判斷；上下文不足列為限制，不捏造證據。Severity 依實際影響，不由規則 ID 固定決定。

## CON-001 — 共享狀態
檢查同步、可見性及安全發布；volatile 不保證複合操作原子性。

## CON-002 — 原子性
檢查 check-then-act、計數器及狀態轉移；使用適合的原子操作或鎖。

## CON-003 — 鎖與死鎖
檢查一致鎖順序、持鎖範圍及 finally 釋放；避免持鎖慢速 I/O。

## CON-004 — 線程池
檢查有界隊列、容量、拒絕、背壓及關閉；不可假定無界隊列安全。

## CON-005 — 取消與超時
檢查 Future 等待、取消及中斷；傳遞或恢復 interrupt 狀態，除非有明確處理契約。

## CON-006 — 異步上下文
檢查 ThreadLocal 清理、交易上下文及異步錯誤傳遞。

## CON-007 — 異步異常
檢查 CompletableFuture/Future 的失敗是否被觀察及正確傳遞，避免假成功。

## CON-008 — 併發容器
ConcurrentHashMap 不使多步操作自動原子；檢查 compute 等操作及外部副作用。

## CON-009 — 生命週期
檢查 Executor 關閉、在途任務及取消後資源釋放；共享池遵循所有權。

## CON-010 — 上下文傳遞
跨線程明確傳遞日誌、安全及業務上下文；不可假定交易上下文自動傳遞。
```

### 2.6 ibm-mq

`skills/ibm-mq/skill.json`

```json
{
  "id": "ibm-mq",
  "description": "IBM MQ評審規則",
  "tags": [
    "java",
    "mq",
    "messaging"
  ],
  "rule_ids": [
    "MQ-001",
    "MQ-002",
    "MQ-003",
    "MQ-004",
    "MQ-005",
    "MQ-006",
    "MQ-007",
    "MQ-008",
    "MQ-009",
    "MQ-010",
    "MQ-011",
    "MQ-012"
  ],
  "match": {
    "paths": [
      "*MQ*.java",
      "*Mq*.java",
      "*Jms*.java",
      "*.mqsc"
    ],
    "imports": [
      "com.ibm.mq",
      "javax.jms",
      "jakarta.jms"
    ]
  },
  "references": [
    {
      "id": "transaction-patterns",
      "path": "references/transaction-patterns.md",
      "required": false,
      "description": "跨資源交易及故障恢復"
    },
    {
      "id": "request-reply",
      "path": "references/request-reply.md",
      "required": false,
      "description": "Request/Reply 超時及關聯"
    }
  ]
}
```

`skills/ibm-mq/SKILL.md`

```markdown
# IBM MQ

只報告有可見證據的缺陷；說明觸發條件、影響及修正方向。依實際版本、架構及資源所有權判斷；上下文不足列為限制，不捏造證據。Severity 依實際影響，不由規則 ID 固定決定。

## MQ-001 — 交易邊界
檢查 syncpoint、commit、backout 及 JMS acknowledgement；未成功處理不得意外確認。

## MQ-002 — 重複消息
考慮 redelivery、未知提交結果及冪等消費；不可假定 exactly-once 業務效果。

## MQ-003 — Poison Message
檢查 backout count、重試上限及隔離策略；不要假定所有 MQ API 自動移動失敗消息。

## MQ-004 — 超時
檢查 receive、request/reply 等待上限及延遲回應處理；避免超時後錯誤更新交易。

## MQ-005 — 資源生命週期
檢查 Connection、Session、Queue 及共享資源所有權；遵循 API 線程安全契約。

## MQ-006 — 跨資源一致性
檢查 DB/MQ 獨立提交故障窗口；驗證 XA/JTA、冪等、outbox、補償或對賬保障。

## MQ-007 — 消息持久性
依業務可靠性選擇 persistence；持久消息不等於業務處理一定成功。

## MQ-008 — Request/Reply
檢查 correlation ID、回應匹配、重複及過期回應；不假定所有協議使用同一 ID 規則。

## MQ-009 — Reconnect
區分可重試連接故障與未知交易結果；恢復 session 及必要狀態，不盲目重發。

## MQ-010 — 消息格式
檢查 CCSID、encoding、schema 版本及長度；兼容舊生產者及消費者。

## MQ-011 — 流量控制
檢查 queue depth、背壓、批次大小及消費速率；缺少負載證據時不斷言瓶頸。

## MQ-012 — 消息順序
檢查並行消費、重試及優先級對順序的影響；僅在業務需要順序時要求保障。
```

### 2.7 sql-db2

`skills/sql-db2/skill.json`

```json
{
  "id": "sql-db2",
  "description": "SQL / DB2評審規則",
  "tags": [
    "sql",
    "db2",
    "jdbc"
  ],
  "rule_ids": [
    "SQL-001",
    "SQL-002",
    "SQL-003",
    "SQL-004",
    "SQL-005",
    "SQL-006",
    "SQL-007",
    "SQL-008",
    "SQL-009",
    "SQL-010",
    "SQL-011",
    "SQL-012",
    "SQL-013",
    "SQL-014"
  ],
  "match": {
    "paths": [
      "*.sql",
      "*Dao*.java",
      "*Repository*.java"
    ],
    "imports": [
      "java.sql",
      "com.ibm.db2"
    ]
  }
}
```

`skills/sql-db2/SKILL.md`

```markdown
# SQL / DB2

只報告有可見證據的缺陷；說明觸發條件、影響及修正方向。依實際版本、架構及資源所有權判斷；上下文不足列為限制，不捏造證據。Severity 依實際影響，不由規則 ID 固定決定。

## SQL-001 — 參數綁定
使用 PreparedStatement 或等效綁定；動態表名、排序字段採允許清單。

## SQL-002 — 交易邊界
檢查 commit、rollback、autocommit 及框架管理責任；不可假定必須手工提交。

## SQL-003 — 隔離級別
依一致性要求選擇 UR/CS/RS/RR；不可為避免鎖等待盲目使用 WITH UR。

## SQL-004 — 鎖及死鎖
檢查長交易、鎖順序、超時及安全重試；區分死鎖與未知提交結果。

## SQL-005 — DML 安全
檢查 UPDATE/DELETE 條件、預期影響行數及交易範圍；明確全表操作意圖。

## SQL-006 — 索引及 Predicate
檢查列上函數、隱式轉型及可索引條件；缺少 access plan 不斷言全表掃描。

## SQL-007 — 查詢效率
檢查 N+1、無必要 JOIN、重複查詢及資料量；依統計及執行計劃驗證。

## SQL-008 — 結果集大小
檢查分頁、fetch size、排序穩定性及內存；fetch size 不等於結果總量上限。

## SQL-009 — NULL 語義
檢查三值邏輯、NOT IN、外連接及聚合；明確 NULL 的業務意義。

## SQL-010 — 數值及日期
檢查 DECIMAL 精度、舍入、溢出、日期範圍及時區；避免隱式轉換。

## SQL-011 — Batch Processing
檢查批次 commit、部分失敗、checkpoint 及安全重跑；不盲目重試已提交部分。

## SQL-012 — DDL Migration
檢查 schema 兼容、鎖、資料遷移及回退；依實際 DB2 平台及版本判斷。

## SQL-013 — 唯一性約束
檢查併發重複插入；不能只靠先查後插，使用適當約束及衝突處理。

## SQL-014 — JDBC 資源
檢查 ResultSet、Statement、Connection 及連線池歸還；遵循框架所有權。
```

### 2.8 linux-shell

`skills/linux-shell/skill.json`

```json
{
  "id": "linux-shell",
  "description": "Linux Shell Script評審規則",
  "tags": [
    "linux",
    "shell",
    "batch"
  ],
  "rule_ids": [
    "SH-001",
    "SH-002",
    "SH-003",
    "SH-004",
    "SH-005",
    "SH-006",
    "SH-007",
    "SH-008",
    "SH-009",
    "SH-010",
    "SH-011",
    "SH-012",
    "SH-013",
    "SH-014"
  ],
  "match": {
    "paths": [
      "*.sh",
      "*.bash",
      "*.ksh",
      "*.zsh"
    ]
  }
}
```

`skills/linux-shell/SKILL.md`

```markdown
# Linux Shell Script

只報告有可見證據的缺陷；說明觸發條件、影響及修正方向。依實際版本、架構及資源所有權判斷；上下文不足列為限制，不捏造證據。Severity 依實際影響，不由規則 ID 固定決定。

## SH-001 — Interpreter
檢查 shebang 與實際 Bash/POSIX/Ksh 語法兼容；不假定 /bin/sh 是 Bash。

## SH-002 — Quoting
引用變量及參數，避免非預期 word splitting/globbing；刻意展開須有明確理由。

## SH-003 — Exit Status
檢查關鍵命令、pipeline 及函數退出碼；set -e 有例外，不能替代明確錯誤處理。

## SH-004 — 文件操作安全
刪除或覆蓋前驗證非空路徑、範圍及目標；使用 -- 或等效防止選項注入。

## SH-005 — Command Injection
避免 eval 或拼接不可信命令；Bash 使用陣列傳參，POSIX 使用安全位置參數。

## SH-006 — Temporary Files
使用 mktemp、適當 umask 及清理；避免可預測文件名及 symlink 競爭。

## SH-007 — Signal Handling
檢查 trap、TERM、INT、EXIT 清理及退出碼保留；不可吞掉取消狀態。

## SH-008 — Concurrency
檢查重複執行、flock 或其他互斥及鎖範圍；單機鎖不等於跨主機協調。

## SH-009 — Atomic File Update
同文件系統暫存後 rename，檢查寫入成功及必要持久化；跨文件系統不保證原子。

## SH-010 — Batch Recovery
檢查批次到齊、超時、checkpoint、部分提交及歸檔失敗後重跑；避免重複執行 SQL。

## SH-011 — Timeout
外部命令及等待循環有合理期限；考慮子進程清理及 timeout 退出碼。

## SH-012 — Permission
採最小權限、umask 及受控 sudo；避免不必要 chmod 777 或 root 執行。

## SH-013 — Logging
區分 stdout/stderr，記錄批次 ID、時間、退出碼及錯誤；不記錄敏感資料。

## SH-014 — 文件遍歷
使用安全 glob 或 find -print0 搭配相容讀取方式；避免解析 ls 或未引用文件名。
```

## 3. 完整 References 文件

以下兩份為可選 references，已在 ibm-mq/skill.json 註冊；請一併建立。required=false 可由 get_reference 按需讀取；required=true 則隨 Skill 原子載入。

`skills/ibm-mq/references/transaction-patterns.md`

```markdown
# 跨資源交易及故障恢復

檢查 DB commit 後 MQ commit 前的故障窗口；XA 必須確認兩資源真正 enlist。Outbox 需同一 DB 交易寫入事件；消費端仍須考慮重複。缺少配置時只描述待確認風險。
```

`skills/ibm-mq/references/request-reply.md`

```markdown
# Request/Reply 超時及關聯

驗證 correlation ID、期限、延遲及重複回應。超時後的狀態轉移應受條件保護；不可假定消息順序或 ID 契約。
```

## 4. 配置及四個 Profile

備份 config.json；以下僅合併片段，保留原模型、憑證及其他配置。預設不強制選擇 Profile；如已有 review.default_profile，需與 profiles.default 一致。

```json
{
  "skills": {
    "roots": [
      "/fpp/oar/config/skills"
    ],
    "mandatory": [
      "general-review",
      "secure-coding",
      "production-readiness"
    ],
    "optional": [
      "java-core",
      "java-concurrency",
      "ibm-mq",
      "sql-db2",
      "linux-shell"
    ],
    "match_optional": true
  },
  "profiles": {
    "root": "/fpp/oar/config/profiles",
    "default": null,
    "projects": {}
  }
}
```

`profiles/java-service.json`

```json
{
  "version": 1,
  "id": "java-service",
  "default_model": "deepseek",
  "focus": "Java 正確性、併發、安全",
  "skills": {
    "roots": [
      "/fpp/oar/config/skills"
    ],
    "mandatory": [
      "general-review",
      "secure-coding",
      "production-readiness",
      "java-core"
    ],
    "optional": [
      "java-concurrency",
      "ibm-mq",
      "sql-db2",
      "linux-shell"
    ],
    "match_optional": true
  },
  "tool_protocol": "json"
}
```

`profiles/mq-service.json`

```json
{
  "version": 1,
  "id": "mq-service",
  "default_model": "deepseek",
  "focus": "MQ 交易、冪等、異步及恢復",
  "skills": {
    "roots": [
      "/fpp/oar/config/skills"
    ],
    "mandatory": [
      "general-review",
      "secure-coding",
      "production-readiness",
      "java-core",
      "ibm-mq"
    ],
    "optional": [
      "java-concurrency",
      "sql-db2",
      "linux-shell"
    ],
    "match_optional": true
  },
  "tool_protocol": "json"
}
```

`profiles/db-batch.json`

```json
{
  "version": 1,
  "id": "db-batch",
  "default_model": "deepseek",
  "focus": "DB2 交易、鎖、批次及重跑",
  "skills": {
    "roots": [
      "/fpp/oar/config/skills"
    ],
    "mandatory": [
      "general-review",
      "secure-coding",
      "production-readiness",
      "sql-db2"
    ],
    "optional": [
      "java-core",
      "java-concurrency",
      "ibm-mq",
      "linux-shell"
    ],
    "match_optional": true
  },
  "tool_protocol": "json"
}
```

`profiles/shell-batch.json`

```json
{
  "version": 1,
  "id": "shell-batch",
  "default_model": "deepseek",
  "focus": "Shell 失敗路徑、互斥及批次恢復",
  "skills": {
    "roots": [
      "/fpp/oar/config/skills"
    ],
    "mandatory": [
      "general-review",
      "secure-coding",
      "production-readiness",
      "linux-shell"
    ],
    "optional": [
      "java-core",
      "java-concurrency",
      "ibm-mq",
      "sql-db2"
    ],
    "match_optional": true
  },
  "tool_protocol": "json"
}
```

所有 Profile 均保留其餘技術為 Optional，以支持混合 PR。匹配為 fnmatch 及新增 diff token，不是語法分析；未匹配的 catalog skill 仍可能被按需檢索。JSON 模式必須有已驗證、alias 匹配的 capability evidence；沒有時將 profile tool_protocol 改為 none，不自動降級。

模型配置合併片段：

```json
{
  "models": {
    "qwen": {
      "capability_evidence": "capabilities/qwen.json"
    },
    "deepseek": {
      "capability_evidence": "capabilities/deepseek.json"
    }
  }
}
```

## 5. 離線檢查及實機 Review

先確認安裝包與正式 RC1-01 驗收一致。以下命令假設 OAR 已安裝並在 PATH，工作目錄及項目名稱按實際環境替換。

``` bash
export OAR_CONFIG=/fpp/oar/config/config.json
oar --version
oar skill-catalog --root /fpp/oar/config/skills
oar skill-load \
  --root /fpp/oar/config/skills \
  --mandatory general-review --mandatory secure-coding \
  --mandatory production-readiness --mandatory java-core \
  --optional java-concurrency --optional sql-db2 \
  --optional ibm-mq --changed-path PaymentMQService.java
oar doctor --check config --llm mock --config "$OAR_CONFIG"
```

逐項確認退出碼為 0 才繼續。Catalog 應包含八個 Skill；上述四個 Mandatory 均載入；Optional 依匹配及預算選擇。\*.java 會廣泛匹配 Java 文件，MQ 文件可能同時選中 concurrency 與 MQ。fnmatch 並非 Java parser；imports 只匹配新增 diff 內容。未選中的獲准 Skill 可在 JSON 模式按需檢索。Manifest 應記錄實際供應、跳過原因、摘要及 Rule IDs。

### 5.1 Dry-run（先 DeepSeek，再 Qwen）

``` bash
oar review --project fps/payment --pr-number 123 \
  --repo /app/repos/payment --profile java-service \
  --model deepseek --config "$OAR_CONFIG" --debug
# 同一 PR 再以 --model qwen 執行，其他參數相同。
```

示例項目及 PR 不是真實資料。兩個 alias 各須 exit 0 + COMPLETED，且無 OneDev 寫入；INCOMPLETE/FAILED 不算功能通過。查看 stderr 的 profile、工具調用、Token、耗時，stdout 的中文報告。LLM 可以直接返回最終結果，沒有 tool call 不一定是失敗；動態檢索驗收須選擇能誘發檢索的測試 PR，記錄實際 get_skill/get_reference 證據，不假定必然發生。

### 5.2 Publication

只在已授權的專用測試 PR 上重用上述命令並加 --publish。OneDev 16.5.8 預期一條 Summary Comment，無 Native Inline。注意重跑可能產生額外評論及 LLM 調用。

## 6. 知識演進及治理

同一 Review 可返回 Knowledge Suggestions：add/update/remove、target、related_findings、title、proposed_content、rationale 及可選 rule_ids。目標是 Skill ID 或 skill_id/reference_id，不是文件路徑。沒有 Catalog 時建議可能省略。無效建議應隔離，不破壞有效 Findings。建議是可選的，沒有建議不代表 Review 失敗。

例如 KS1 建議為 ibm-mq 補充延遲回應處理，人工確認後新增未使用的 MQ-013 並同步 metadata。先審核是否與內部規範一致，再在內部 Git repo 提交 PR，保留來源、審核人、版本及變更原因。不得讓模型直接寫入知識庫。可用 AI 離線整理現有規範，但 RC1 沒有 knowledge-init 命令；該命令僅為後續構想。

## 7. 補充驗收 Checklist

所有狀態初始為 PENDING；此表不替代正式 RC1-01 至 RC1-15。記錄實際 archive SHA256、source commit、模型 alias、protocol、測試 PR、日期及證據（內部保存）。

| ID    | 驗收及預期                                                       | 狀態 / 證據 |
|-------|------------------------------------------------------------------|-------------|
| KB-01 | 八組文件、92 個 Rule IDs、JSON 合法、無 symlink                  | PENDING     |
| KB-02 | skill-catalog 八個 ID；skill-load 四個 Mandatory 及合理 Optional | PENDING     |
| KB-03 | doctor 配置檢查成功；Profile、alias、evidence 正確               | PENDING     |
| KB-04 | DeepSeek dry-run exit 0 / COMPLETED / 零寫入                     | PENDING     |
| KB-05 | Qwen dry-run exit 0 / COMPLETED / 零寫入                         | PENDING     |
| KB-06 | 實際 JSON get_skill / get_reference 證據；受控預算               | PENDING     |
| KB-07 | Manifest 與 Rule 引用一致；catalog-only 不可引用                 | PENDING     |
| KB-08 | 建議為中文、合法目標、人工處理；知識文件不變                     | PENDING     |
| KB-09 | 專用 PR publish 一條 Summary；16.5.8 零 inline                   | PENDING     |
| KB-10 | 兩 alias telemetry、stdout/stderr 隔離、敏感資料不外洩           | PENDING     |
| KB-11 | 至少五個代表性真實 PR，記錄誤報、漏報及改進建議                  | PENDING     |
| KB-12 | 隔離測試配置中缺失 Mandatory 或無效 evidence，應拒絕成功發佈     | PENDING     |

驗證知識文件不變可在 Review 前後分別執行以下命令，保存到知識庫之外並比較（在 Bash 中使用 pipefail；任何讀取錯誤均須處理）：

``` bash
set -o pipefail
snapshot_skills() {
  (cd /fpp/oar/config/skills && \
    find . -type f -print0 | sort -z | xargs -0 -r sha256sum)
}
# Review 前
snapshot_skills > /tmp/oar-skills-before.sha256 || exit 1
# 執行已授權的 Review 後
snapshot_skills > /tmp/oar-skills-after.sha256 || exit 1
diff -u /tmp/oar-skills-before.sha256 /tmp/oar-skills-after.sha256
```

## 8. 來源及限制

基於 PR \#73 commit b9e0bde6f390c642e7f01c54b891133aef45c598 的文件契約：

- [docs/skills.md](https://github.com/jxb8901/onedev-ai-reviewer/blob/b9e0bde6f390c642e7f01c54b891133aef45c598/docs/skills.md)
- [docs/profiles.md](https://github.com/jxb8901/onedev-ai-reviewer/blob/b9e0bde6f390c642e7f01c54b891133aef45c598/docs/profiles.md)
- [docs/suggestions.md](https://github.com/jxb8901/onedev-ai-reviewer/blob/b9e0bde6f390c642e7f01c54b891133aef45c598/docs/suggestions.md)
- [docs/acceptance/0.2.0-rc1.md](https://github.com/jxb8901/onedev-ai-reviewer/blob/b9e0bde6f390c642e7f01c54b891133aef45c598/docs/acceptance/0.2.0-rc1.md)
- [samples/profiles/java-service.json](https://github.com/jxb8901/onedev-ai-reviewer/blob/b9e0bde6f390c642e7f01c54b891133aef45c598/samples/profiles/java-service.json)

本指南未在內網 RC1 實際執行；規則、配置路徑及測試項目為建議。正式驗收仍以批准的 RC 安裝包、完整回歸及 \#51 人工批准為準。


## 9. 業界參考及正反例

以下為延伸閱讀，規則為原創摘要而非標準全文；需核對實際平台版本。

- [Google Engineering Practices](https://google.github.io/eng-practices/) — 通用評審。
- [OWASP ASVS](https://owasp.org/www-project-application-security-verification-standard/) — 安全。
- [Oracle Secure Coding Guidelines](https://www.oracle.com/java/technologies/javase/seccodeguide.html) — Java。
- [IBM MQ Documentation](https://www.ibm.com/docs/en/ibm-mq) — MQ。
- [IBM Db2 Documentation](https://www.ibm.com/docs/en/db2) — SQL、交易及鎖。
- [OWASP SQL Injection Prevention](https://cheatsheetseries.owasp.org/cheatsheets/SQL_Injection_Prevention_Cheat_Sheet.html) — SQL 安全。
- [Google Shell Style Guide](https://google.github.io/styleguide/shellguide.html)、[ShellCheck](https://www.shellcheck.net/) — Shell。
- [Google SRE Books](https://sre.google/books/) — 運維。

| 規則 | 反例 | 正例或可接受條件 |
|---|---|---|
| JAVA-003 | catch 後返回成功 | 傳遞 cause 或完成補償並返回錯誤 |
| MQ-006 | DB commit 後 MQ commit，無恢復保障 | 已驗證 XA 或冪等及恢復機制 |
| SQL-006 | DATE(CREATE_TS) 過濾大量資料 | 使用等價範圍條件；以 access plan 驗證 |
| SH-003 | SQL 失敗仍歸檔 | 檢查退出碼，失敗停止；另處理部分提交 |

CI 可另用 Checkstyle、SpotBugs、PMD、SAST、ShellCheck 等；RC1 不直接執行這些工具。驗收增加四個 Profile 的代表性 PR，記錄規則命中、誤報、漏報及 Token 成本；所有實機結果仍 PENDING。
