# ARMSX3-15 功耗 A/B（分支 power-ab，不合 dev）

画质不变：Shader Precision 默认 High，本分支不改任何画质设置。

## 本分支改动
- 移除我们自己的 perf 诊断采样：每秒 IOSDIAG perf 行、逐帧 frame-time 窗口、
  GPU command-buffer 计时钩子、每 5 秒 threads busy 行全部去掉。
- 保留：上游 RPCS3.log、stall 卡死检测 dump、verbose/quiet 日志通道维护、
  JIT prepare 一次性行、内存压力行。
- 预期收益小但确定：少一个每秒唤醒做 vm/io/malloc/GPU 统计的线程，
  少逐帧锁和逐 CB 钩子。真机对比看同场景 10 分钟电量/发热档位。

## GETLLAR A/B（不用出包，设置里切）
现状种子 50。设置项：核心 → SPU GETLLAR 忙等百分比
（Core: SPU GETLLAR Busy Waiting Percentage），可全局改，也可 per-game 改
（长按游戏 → 自定义设置）。改完重启游戏生效。

同场景 A/B 方法（《超ヒロイン戦記》同一存档同一关卡）：
1. A=50 跑 10 分钟，记：平均帧率（游戏内/体感）、机身发热、10 分钟掉电%。
2. B=25 同场景跑 10 分钟，同样记录；再 C=0 跑一轮。
3. 判定：帧率不掉、掉电/发热更低的那档胜出；0 档若出现卡顿/音画不同步
   立刻退回 25。注意部分游戏 GETLLAR 0 会严重卡顿（上游 per-title 配置
   只对少数标题设 0），所以先 per-game 试，不要直接改全局默认。
4. 结果回填：胜出值只先写进该游戏 per-game 配置；要改全局种子需 GPT 审核+用户 review。

## PPU 自旋定位方案（ARMSX3_WATCH_SPIN，未实现，先方案）
现状：PPU 中位占用 ~102%，自旋等待是主要热源；代码里没有现成 poll-park 开关，
也没有 ARMSX3_WATCH_SPIN 环境开关（已核 dev 分支）。
定位步骤（下一分支做，不在本分支混改）：
1. 环境变量 ARMSX3_WATCH_SPIN=1 时，diag 线程每秒采样每个 PPU 线程的
   CIA/LR（复用 stall dump 已有的 PPUThread 读取路径），统计热点地址分布，
   只在该开关开启时采样，默认零开销。
2. 热点若集中在少数等待循环地址，再看该循环等的是什么（锁/事件/RSX 同步），
   决定能否 park（futex 式等待）或降轮询频率；不能改语义的只降频。
3. 验证：同场景 A/B 帧率不变、PPU 占用和掉电下降才保留；合并需 GPT 审核+用户 review。
