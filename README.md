# dsh-brep · B-rep 内核

**直连 OpenCASCADE 的精确 B-rep。** 不是网格，不是 CAD 界面的自动化，也不是“给建模建议”——它把精确几何和拓扑的根表示交到模型手里。

一个工具 `brep`，一个必填参数 `op`；形状按句柄 `s1`, `s2`, ... 在**当前会话**里持久，句柄号单调递增、**永不复用**。创建/导入、查看拓扑与几何语义、质量属性、布尔、圆角/倒角、截面、变换、清理、最小间隙、导出 STEP/BREP/IGES/STL。

## 安装（从 GitHub）

要求 DSH `0.3.0-rc.2` 或兼容的 `0.3.x`，以及带 OCP 的 Python 3（本仓库在
Windows / Python 3.11.3 / OCP 8.0.1.1 上验证）。使用默认的 `python` 命令时：

```powershell
python -m pip install -r requirements.txt
dsh plugin --profile desktop add github:PAGITYNEMO/dsh-brep
```

也可以在 **插件 → 添加插件** 中输入 `https://github.com/PAGITYNEMO/dsh-brep`，
安装后点**立即启用**。若 DSH 使用的 Python 不是装好 OCP 的那个，把启动 DSH
的环境中的 `DSH_BREP_PYTHON` 设为该解释器的绝对路径。本地克隆安装同样可用：
`git clone https://github.com/PAGITYNEMO/dsh-brep.git` 后，从 DSH 插件页选择该目录，
或使用 `plugin_manager action=install_bundle target="<绝对路径>"`。

**0.2.0 的实质变化**：`section` 改为无限平面并修正默认 origin；invalid / 空结果不再 `ok:true`；句柄删除后不复用、`list` 报告损坏句柄、`inspect` 返回 `topology_hash`（`fillet`/`chamfer` 可用 `expected_hash` 守卫边号）；`_num` 改为 8 位有效数字；STEP 单位信息回报、导出可选单位、format 大小写/别名修复；最重要的新能力是 **`inspect detail:"geometry"`**（顶点坐标、边端点/closed/邻接面、面朝向修正法向与圆柱/圆锥/球/环面参数）。另有 `section filled:true`（面积/环数/形心）、`clean`（unify same-domain）与 `distance`。

**0.2.1（verification 修复）**：`section` 在台阶/肩面（flange z=6、stacked z=10）现在**合并共面 region**，`edge_length`/`loop_count`/`counts.edges` 是并集 2D region 的边界（285.25661 / 8 / 8 与 80 / 1 / 4），并带 `boundary_merged:true`；无法合并时给 `boundary_ambiguous:true` + `warning`。**坐标类数值**改用 15 位有效数字（8 位的体积/面积/长度口径不变）：大坐标 + 小尺度下 bbox 宽度、centroid、`section.origin` 不再塌缩/串位。`distance.touching` 改为 `gap <= tolerance`，默认 `tolerance = max(1e-12 × 较大 bbox 对角线, 1e-12)`，可用 `tolerance` 显式覆盖（1e10 尺度 gap=1 不再误报 touching）。legacy 空 compound 在 `list` 里 `valid:false, empty:true` + warning。`limit=1000` 文案改为“已达上限、无分页”；intersect 贴面文案改说 no shared volume。

**0.2.2（度量精度）**：`_num` 从 8 位有效数字提到 **15 位有效数字**，覆盖 `volume`/`area`/`edge_length`/`radius`/长度/角度等全部数值输出；`lib/tool.js` 的 `fmt` 同步去掉 `toFixed(4)`，文本按 15 位有效数字输出。例：flange `volume=11996.6113707044`、`area=6162.79947669412`、`edge_length=780.743302649857`；真实 `47026.571722` 不再被 0.2.1 的 8 位舍成 `47026.572`；`inspect` 的 JSON 与文本都保留 6 位以上小数；`6000/2200/60` 等精确值不变。0.2.1 及更早小节里写的 `11996.611`/`1547.0459`/`285.25661`/`5974.24778` 等是旧 8 位口径的四舍五入，0.2.2 起实际输出 15 位。

Wire 成本：**约 420 cl100k tokens**（name + description + parameters；0.1.0 实测 345，描述加了解释性字段后按同口径估算）。

## 为什么是“Surface 级”的

| 普通 3D 工具 | `dsh-brep` |
|---|---|
| 从截图/网格猜形状 | 从根表示工作：`TopoDS_Shape` 的精确面、边、顶点、solid/shell 拓扑 |
| 三角面片近似 | 精确曲面求交、布尔、圆角、倒角、截面 |
| 只给“长宽高” | volume / area / 惯性中心 / bbox / edge_length / valid，以及 **顶点坐标、边端点/邻接面、面法向/半径/轴** |
| 导出/量测要过 GUI | 一个调用直达内核；可直接把任意边编号交给 fillet/chamfer，并用 `topology_hash` 防止边号过期 |
| 形状是文件里的黑盒 | 句柄 `s1` 是你的一张图；操作返回新的 `s2`，旧图仍可查 |

输出是 OpenCASCADE 的精确 B-rep；需要网格时才在 `.stl` 导出时做一次 tessellation。

## 工具

```js
brep({ op: "primitive", args: { kind: "box", size: [10, 20, 30] } })
// created box -> s1: solid; 1 solid, 1 shell, 6 face, 12 edge, 8 vertex; volume=6000 ...
```

句柄：

- `s1`, `s2`, ... 每个 session 独立；创建 / import / boolean / transform / fillet / chamfer / section / clean 都返回新句柄。
- 状态在 `%TEMP%/dsh-brep/<session-hash>/sN.brep`（可用 `DSH_BREP_STATE_DIR` 改根目录）；不会写进你的项目，除非你 `export`。
- **句柄号永不复用**：`delete s2` 之后下一个新句柄是 `s3`（即使删的是最大号）。`sN.brep` 旁边有 `state.json`（`next` 计数器 + `deleted` tombstone 列表）；0.1.0 留下的旧 state 目录（没有 `state.json`）会自动按现有最大号迁移（0.1.0 没记 tombstone，迁移前已删的号无从得知；迁移之后的删除受保护）。
- 访问已删除句柄仍是 `UNKNOWN_SHAPE`，message 会说明 `was deleted; handle numbers are never reused`。
- `list` 不会静默吞掉坏句柄：返回 `shapes` 同时有 `corrupt: [{shape, error:{code,message}}]`（损坏/截断的 `.brep` 文件从 `shapes` 里消失，但会出现在 `corrupt`，文本里也有 `corrupt s1: LOAD_FAILED — ...`）以及对应的 `warnings` 字符串列表。0.1.0 留下的空 compound 仍会列在 `shapes` 里，但 `valid:false` 且 `empty:true`，`warnings` 里有一条 `EMPTY_SHAPE`（0.2.0 曾把它报成 `valid:true`）。
- 句柄对应的 face / edge id 是 `inspect` 的 1-based 序号（`TopExp.MapShapes` 顺序），同一次 inspect 的编号可直接给 fillet/chamfer。**但每次新操作的拓扑可能重排**，所以 `inspect`（以及每个返回新句柄的 op）带 `topology_hash`——顶点坐标/顺序、边端点/长度/朝向、面面积/形心/线框数/拓扑计数的 sha256 摘要。把旧 hash 传给 `fillet`/`chamfer` 的 `expected_hash`：不匹配就 `HASH_MISMATCH` 且不动任何东西；它默认不要求，不传照旧工作。

### op 一览

| op | args | 说明 |
|---|---|---|
| `primitive` | `{kind, size}` | `box [dx,dy,dz]`、`cylinder [r,h]`、`sphere r`、`cone [r1,r2,h]`、`torus [R,r]`；都从原点沿 +Z。`cone` 的 r1==r2 按圆柱处理；`torus` 要求 minor < major（否则 `INVALID_ARGUMENT`） |
| `import` | `{path}` | `.step/.stp`、`.brep/.brp`、`.iges/.igs`；相对路径相对 session cwd；STEP 会返回 `units` |
| `inspect` | `{shape, detail?, limit?}` | `detail`: `summary`（默认）/ `faces` / `edges` / `geometry` / `all`；`limit` 1–1000（默认 100，响应带 `limit`）；每次都带 `topology_hash` |
| `boolean` | `{a, b, kind}` | `kind`: `fuse` / `cut`（a−b）/ `intersect`；invalid → `BOOLEAN_INVALID`，空 → `EMPTY_RESULT` |
| `transform` | `{shape, translate?, rotate?, scale?}` | 顺序：scale → rotate（绕原点）→ translate；`rotate:[ax,ay,az,deg]` 或 `{axis:[...],angle_deg}` |
| `fillet` | `{shape, radius, edges?, expected_hash?}` | 省略 `edges` = 所有边；否则用 `inspect detail:"edges"` 的 id；invalid 结果 → `FILLET_INVALID` |
| `chamfer` | `{shape, distance, edges?, expected_hash?}` | 同上，距离倒角；invalid → `CHAMFER_INVALID` |
| `section` | `{shape, origin?, normal?, filled?}` | 无限平面截切；默认 origin=bbox 中心、normal=+Z；返回交线 edge 形状（肩面时是并集 region 边界）；`filled:true` 加面积/环数/形心 |
| `export` | `{shape, path, format?, deflection?, unit?}` | 按扩展名：`.step/.stp` `.brep/.brp` `.iges/.igs` `.stl`；`format` 大小写/别名不敏感；`unit` 仅 STEP（默认 MM） |
| `list` | `{}` | 列出当前会话句柄摘要 + `corrupt` |
| `delete` | `{shape}` | 删除一个句柄（记 tombstone，号不复用） |
| `clean` | `{shape}` | `ShapeUpgrade_UnifySameDomain` 合并同域面/边（贴面 fuse 的 10 面 → 6 面），返回新句柄 |
| `distance` | `{a, b, tolerance?}` | `BRepExtrema_DistShapeShape` 最小间隙 + `point_a`/`point_b` + `touching` + `tolerance`；`touching = distance <= tolerance`（默认 `max(1e-12×较大bbox对角线, 1e-12)`，可显式覆盖） |
| `help` | `{}` | 返回这几行用法 |

`inspect summary` 给（旧字段与数字不变，新增 `topology_hash` 字段/文本行）：

```text
s1: solid; 1 solid, 1 shell, 6 face, 12 edge, 8 vertex;
volume=6000 area=2200; bbox=[0, 0, 0, 10, 20, 30]; centroid=[5, 10, 15]
  topology_hash: sha256:4f9770f7c8170a4298e88276875baa7c9e7129d41a746c62ae0cf4dff01c6918
```

`detail:"faces"` 另有每面的 `id / type / area / center`；`detail:"edges"` 另有每条边的 `id / type / length / center`。截断时会给 `faces_truncated` / `edges_truncated`（值是总数）和提示。`detail:"all"` 现在是 summary + 下面几何语义的 rich `faces`/`edges` + `vertices`（旧 `faces`/`edges` 的字段是它的子集）。

## 几何语义：`inspect detail:"geometry"`

这是 0.2.0 最重要的新能力：把任意 B-rep 的**几何语义**读出来，而不只是面积/长度。

```jsonc
// inspect {shape:"s1", detail:"geometry", limit:100}
{
  "vertices": [{ "id": 1, "point": [0, 0, 30] }],
  "edges": [{
    "id": 1, "type": "Line", "length": 30, "center": [0, 0, 15],
    "start": [0, 0, 0], "end": [0, 0, 30],
    "closed": false, "degenerate": false,
    "adjacent_faces": [1, 4],
    "line": { "origin": [0, 0, 0], "direction": [0, 0, 1] }
    // 若是 Circle: "circle": { "center": [0,0,10], "radius": 3, "normal": [0,0,1] }
  }],
  "faces": [
    { "id": 1, "type": "Plane", "area": 600, "center": [0, 10, 15],
      "orientation": "reversed", "wire_count": 1, "edges": [1, 2, 3, 4],
      "normal": [-1, 0, 0], "origin": [0, 0, 0] },
    { "id": 4, "type": "Cylinder", "area": 188.49556, "center": [0, 0, 5],
      "orientation": "forward", "wire_count": 1, "edges": [1, 2, 3],
      "radius": 3, "axis_dir": [0, 0, 1], "axis_point": [0, 0, 0] }
  ],
  "wire_count": 6,
  "totals": { "vertices": 8, "edges": 12, "faces": 6, "wires": 6 },
  "truncated": false
}
```

- **id 口径**：`vertices` / `edges` / `faces` 的 id 与 `detail:"faces"`/`"edges"` 的 1-based 序号完全一致。
- **顶点**：`BRep_Tool.Pnt_s` 的坐标。
- **边**：`start`/`end` = 曲线参数域第一/最后点的坐标（`BRepAdaptor_Curve.Value(FirstParameter/LastParameter)`）；`closed` 来自 `BRep_Tool.IsClosed`（闭合圆 `start == end`）；`adjacent_faces` 是 `TopExp.MapShapesAndAncestors` 的面 id（升序；box 每条边恰好 2 个；**seam 边/非流形边可以只有 1 个**——例如圆柱的 seam 边 `adjacent_faces=[1]`，以及圆柱端面圆边那样 2 个面时才是 2 个）；`Line` 加 `line:{origin,direction}`，`Circle` 加 `circle:{center,radius,normal}`，`Ellipse` 加 `ellipse:{center,major_radius,minor_radius,normal}`；`degenerate` 标退化边。
- **面**：`area` 面积、`center` 面积形心（**不是**轴心）；`orientation` 是 `forward`/`reversed`；`wire_count` 该面的环数，`edges` 该面的边 id。
  - `Plane`：`normal`、`origin`。`normal` 已按 face orientation 修正 → 对封闭实体是**朝外**法向（box 的 6 面正好是 ±X/±Y/±Z）。
  - `Cylinder`：`radius`、`axis_dir`、`axis_point`（底层圆柱面的轴线与轴上一点；孔的轴点常是孔的底部圆心）。
  - `Cone`：`ref_radius`、`semi_angle_deg`、`axis_dir`、`axis_point`。`semi_angle_deg` 是 OCCT `gp_Cone::SemiAngle()` 的**带符号**角度（可负，例如倒锥 `-16.699244`）。
  - `Sphere`：`radius`、`sphere_center`；`Torus`：`major_radius`、`minor_radius`、`axis_dir`、`axis_point`。
  - `BSplineSurface` / `BezierSurface` 只给摘要：`bspline`/`bezier` = `{degree_u, degree_v, poles_u, poles_v, knots_u, knots_v, rational_u, rational_v}`（不 dump poles）。
- **截断**：`limit` 同时限制 `vertices`/`edges`/`faces` 三个列表各自最多返回多少项；截断时 `truncated:true`，并给 `vertices_truncated` / `edges_truncated` / `faces_truncated`（各自的总数）；`totals` 始终给全量计数（含 `wires`）。`wire_count` 是整个形状的 wire 数（`detail:"faces"` 的 `wire_count` 是单面的）。

验收（`test/brep.test.mjs` 断言了这些数）：

- **box 10×20×30**：8 个顶点恰为 8 个角点；12 条 Line 边每条 `adjacent_faces` 2 个且互异、两个面都列了该边；6 个 Plane 的 `normal` 集合 = ±X/±Y/±Z；`wire_count` 6。
- **cylinder r=3 h=10**：1 个 Cylinder 面 `radius=3, axis_dir=[0,0,1], axis_point=[0,0,0]`；2 条 Circle 边 `closed:true, circle.radius=3, adjacent_faces` 各 2 个；3 个 face / 3 条 edge / 3 条 wire（含 seam）。
- **flange.step**：12 面 / 27 边 / 18 顶点 / 27 wires；9 个 Cylinder 半径集合 `{24, 11, 7, 2.4×6}`；6 个螺栓孔 `axis_dir=[0,0,1]`、`axis_point` 的 (x,y) 都在 R=16.5 的圆上（`(±16.5,0)`, `(±8.25,±14.289)`）；3 个 Plane 是 z=0（法向 −Z，8 wires）、z=6（+Z，8 wires）、z=18（+Z，2 wires）；8+8+2+9=27 与总面积/体积 11996.6113707044 一致。

## `section`：无限平面 + `filled:true`

- `origin` 缺省 = **bbox 中心** `[(xmin+xmax)/2, (ymin+ymax)/2, (zmin+zmax)/2]`（0.1.0 把 x/y/z 串轴成了 `[0,30,15]`）；`normal` 缺省 `[0,0,1]`。
- 用 `BRepAlgoAPI_Section(shape, gp_Pln(origin, normal))` 的**无限平面**重载：结果只取决于平面，同一平面上任意 in-plane origin（哪怕 `[10105, 10010, 15]`、`[0, 0, 15]`）结果完全相同（0.1.0 用有限平面片，origin 偏 55 会把 60 切成 32.2497，偏 100 直接 `NO_SECTION`）。
- 结果是只含交线的 edge 形状（可再 `inspect detail:"edges"` / `"geometry"` 取 1-based id）；`counts.faces` 为 0；`NO_SECTION` 当平面不与形状相交。
- **多实体 compound 按并集**：先 fuse 各 solid 再求交（0.1.0 对每个 solid 分别求交，两个重叠 10 立方体给出 10 条边 / 长度 70；并集 15×10 矩形是 8 条边 / 长度 50 / 面积 150 / 1 环）。如果多个 solid 无法合法合并 → `SECTION_FAILED`。
- **台阶/肩面平面的边界口径（0.2.1）**：平面恰好与内部台阶面重合时（flange z=6 是底盘顶面/凸台肩面；20×20×10 底座 + 10×10×10 凸台的 z=10），`BRepAlgoAPI_Section` 会返回"与平面共面的那个面的整圈边界"（多出 r=11 的内界面圆 / 内 10×10 方环），`Common` 也把截面拆成 2 个共面 region。0.2.1 的 `filled:true`（以及默认 section 在检测到平面与某个平面 face 共面时）会走 **并集 2D region 边界口径**：`Common(shape, 大平面)` → `ShapeUpgrade_UnifySameDomain(..., UnifyEdges=False, UnifyFaces=True)` 合并共面 faces、消去共享内边（保留原有边界边分段，所以重叠双盒 union 仍是 8 条边界边）→ 取合并后 region 的 edges 作为返回的 edge 形状。于是：
  - `edge_length` = 并集 region 的边界周长（= 截面周长），`loop_count` = 合并后 region 的 wire 数（外环+真孔），`counts.edges` = 边界边数，`region_faces` = 合并后的 region 面数（正常为 1），`area`/`centroid` 不变。
  - 成功合并时响应带 `boundary_merged:true`、`boundary_ambiguous:false`（非肩面平面 `boundary_merged` 不出现，`boundary_ambiguous:false`）。
  - 若合并失败（Unify 失败/面积变了/BRepCheck 不过），保留原始 edge 形状并显式 `boundary_ambiguous:true` + `warning`：此时 `edge_length`/`loop_count` 可能含内部界面环，**不能当截面周长**（area/centroid 仍是总 region 值）。
  - 验收（0.2.0 → 0.2.1）：**flange z=6** `edge_length 354.37165 → 285.25661`、`loop_count 10 → 8`、`region_faces 2 → 1`、`counts.edges 9 → 8`（area 1547.0459、centroid [0,0,6] 不变）；**stacked z=10** `120 → 80`、`3 → 1`、`2 → 1`、`8 → 4`（area 400 不变）。z=5.999 / 6.001 与 z=9.999 / 10.001 保持 285.25661/8 与 113.09734/2、80/1 与 40/1。
- `filled:true`：在同一个平面上放一个足够大的有限面（以 bbox 中心在平面上的投影为中心，所以 in-plane origin 再远也不影响），`Common(shape, face)` 后给 `area`（面积）、`loop_count`（合并后 region 的 wire 数，外环+真孔）、`centroid`（3D 形心）、`region_faces`、`degenerate`（面积 0 的切线退化）、`boundary_ambiguous`。切线只在边上时给 `area:0, loop_count:0, region_faces:0, degenerate:true`（不报错）。
- 验收（15 位口径）：box z=15 → `area=200, edge_length=60, loop_count=1, centroid=[5,10,15]`；flange z=3 → `area=1547.04588633376, edge_length=285.256612945953, loop_count=8`；z=6 → 同 z=3，另 `loop_count=8, region_faces=1, counts.edges=8`；z=10/15/18 → `area=226.194671058465, edge_length=113.097335529233, loop_count=2`；重叠双盒 z=5 → `area=150, edge_length=50, loop_count=1, centroid=[7.5,5,5]`。

## 有效性门禁（0.2.0）

0.1.0 只检查 `IsDone()`：全 12 边 `fillet r=5.1` 给出 `ok:true, valid:false, volume=7936.83`（比原体 6000 还大）。现在：**fillet / chamfer / boolean / transform / section（含 filled 的 region）/ clean / primitive 之后都检查非空 + `BRepCheck_Analyzer(shape).IsValid()`**：

- invalid 结果**不落盘、不发句柄**，返回 `FILLET_INVALID` / `CHAMFER_INVALID` / `BOOLEAN_INVALID` / `TRANSFORM_INVALID` / `SECTION_INVALID` / `CLEAN_INVALID`，message 明确提到 `BRepCheck_Analyzer reports invalid` 和 `no handle was created`。`fillet r=5.1` 现在是 `ok:false, error.code:"FILLET_INVALID"`，`list` 里不会多出句柄，下一次新句柄号也不会被占。
- **空结果不是成功**：`intersect` 按**体积**语义——只有零体积交集（不相交、或只贴面/贴棱/贴点）→ `EMPTY_RESULT`，message 写 `no shared volume (... only touch along faces/edges/vertices; touching contact has zero volume)`（0.2.0 曾误称 "no shared volume, face, edge or vertex"，而贴面盒确实共享面）；`cut` 把 a 削光也是 `EMPTY_RESULT`；没有空 compound 句柄可继续 `inspect`/`export`。
- 空 shape 不能 `inspect`/`export`：`EMPTY_SHAPE`（0.1.0 留下的空 `.brep` 句柄也会被拒；`export` 不会写文件）。
- `import` 不拒绝 invalid 的 STEP：仍然返回 `valid:false` 让你检查（与 0.1.0 一致）。
- 注意：`valid` 是 `BRepCheck_Analyzer` 的拓扑/几何有效性，不是“语义质量”保证；自交 torus 这种已从 `primitive` 入口拒绝。

## 数值与单位

- **数值（0.2.2 起统一 15 位有效数字）**：`_num` 从 8 位提到 **15 位有效数字**（`float(f"{x:.15g}")`）——`volume`/`area`/`edge_length`/`radius`/长度/角度等全部度量输出都保留 6 位以上小数（例：flange `volume=11996.6113707044`、`area=6162.79947669412`、`edge_length=780.743302649857`；真实 `47026.571722` 输出原值，不再被舍成 `47026.572`）；`6000`/`2200`/`60` 等精确值不变。**坐标类数值**（bbox、centroid、`section.origin`、vertices/edges/faces 的点、axis_point、distance 的 point_a/point_b）同为 **15 位有效数字**（`_coord`）；`lib/tool.js` 的 `fmt` 去掉了 `toFixed(4)` 与 `toExponential(4)`，文本也按 15 位有效数字输出。0.2.1 及更早小节中的 8 位四舍五入值（`11996.611`、`1547.0459`、`285.25661`、`5974.24778` 等）是旧口径，0.2.2 实际输出更多位。
  - 大坐标 + 小尺度：box scale 1e-8 再 translate `[100,200,300]` → bbox `[100,200,300,100.0000001,200.0000002,300.0000003]`、centroid `[100.00000005,200.0000001,300.00000015]`（0.2.0 的 8 位会塌成 `[100,200,300,100,200,300]` / `[0,0,0]`）。
  - 10×20×30 box translate `1e8`/`1e9`/`1e10` → bbox 宽仍为 10、centroid = `shift+5`、默认 `section.origin` = `shift+5` = 所报 bbox 中心（0.2.0 在 1e9 把 bbox 宽塌成 0、centroid/origin=1e9 与 bbox 中心 1e9+5 自相矛盾）。`_rescaled_centroid` 也用未舍入坏掉的 bbox 对角线，因此大坐标下的极小实体也能恢复质心。
  - 小尺度：box scale 1e-4 → `volume=6e-9, area=2.2e-5, bbox=[0,0,0,0.001,0.002,0.003], centroid=[0.0005,0.001,0.0015]`；再 scale 1e-4 → `volume=6e-21, bbox=[0,0,0,1e-7,2e-7,3e-7]`，质心由缩放副本恢复为 `[5e-8,1e-7,1.5e-7]`（GProp 对大质量以下会返回原点）。极小尺度下个别积分量仍受 OCCT 自身精度限制。
- **distance 的 tolerance**：`touching = distance <= tolerance`，响应带 `tolerance`。默认 `tolerance = max(1e-12 × max(两个形状的 bbox 对角线), 1e-12)`；也可显式传 `tolerance`（非负有限数）覆盖。1e10 尺度（diag≈1.73e10）默认 ≈0.0173，所以真实 gap=1 → `touching:false`（0.2.0 用 `1e-9×scale≈17.3`，误报 `touching:true`），gap=0 仍 `touching:true`；普通 mm 尺度 gap=1 的 tolerance≈1.7e-11。`point_a`/`point_b` 也因 15 位坐标而不再被舍成同一点。
- **STEP 单位（修正了 0.1.0 README 的说法）**：OCCT 的 `STEPControl_Reader` 会把文件里声明的长度单位**换算到 mm**（`SystemLengthUnit()==1.0`）。所以 `import` 返回的 volume/bbox 一律是 mm 数值；同时 `import` 响应带 `units: {file_units, file_angle_units, file_solid_angle_units, system:"mm", system_length_unit:1.0}`（例如 INCH 文件 `file_units:["INCH"]`，回读 volume 仍是 6000 mm³；mm 文件是 `["millimetre"]`）。
- **导出单位**：STEP 默认 `unit:"MM"`；`unit` 可选 `MM` / `CM` / `M` / `INCH` / `FT`（别名 `mm/cm/m/in/inch/ft` 等），响应带 `unit`。例如 `export {shape, path:"inch.step", unit:"INCH"}` 回读仍是 6000（reader 换算回 mm）。`unit` 只对 STEP 有效，给 STL/BREP/IGES 会 `INVALID_ARGUMENT`。
- BREP 没有单位元数据（数值按 mm 原样读写）；IGES 由 OCCT reader 自己的单位规则读入（0.2.0 不单独返回 IGES 的 `units`）。
- **format**：大小写不敏感并支持缩写——`STEP`/`stp`/`.stp`、`BRP`、`IGS` 都行；`format` 与 path 扩展名冲突（`format:"stl"` + `x.step`）→ `INVALID_ARGUMENT` 说清楚而不是静默写错；path 是已存在目录 → 明确 `export path is an existing directory`；未知扩展 → `UNSUPPORTED_FORMAT`；空 STEP 文件 → `IMPORT_FAILED` 并说明 0 字节。

## 一个完整工作流

```js
brep({ op: "primitive", args: { kind: "box", size: [40, 30, 12] } })
brep({ op: "primitive", args: { kind: "cylinder", size: [6, 30] } })
brep({ op: "transform", args: { shape: "s2", translate: [20, 15, 0] } })
brep({ op: "boolean", args: { a: "s1", b: "s3", kind: "cut" } })        // s4: plate with bore
const edges = brep({ op: "inspect", args: { shape: "s4", detail: "edges" } })
brep({ op: "fillet", args: { shape: "s4", radius: 1.5, edges: [3, 7],
                             expected_hash: edges.topology_hash } })      // s5: safe edge ids
brep({ op: "inspect", args: { shape: "s5", detail: "geometry" } })       // radii, axes, normals…
brep({ op: "export", args: { shape: "s5", path: "plate.step", unit: "MM" } })
```

更完整的示例：[`examples/flange.step`](./examples/flange.step)（由本插件实际构造的圆法兰：底盘 + 凸台 + 中心孔 + 6 个螺栓孔，volume=11996.6113707044）和 [`examples/flange-filleted.step`](./examples/flange-filleted.step)（在本会话里对 `flange.step` 的 s1 做 fillet：外盘上缘+凸台上缘，r=1，volume=11950.0203330832，14 面 31 边 20 顶点）。来源脚本：[`examples/build-flange.mjs`](./examples/build-flange.mjs)。

## 错误

错误统一为 `brep: CODE — message. fix.`，不抛裸异常；典型：

- `UNKNOWN_SHAPE`：句柄不存在（已删除的会说明 deleted / never reused）；
- `FILE_NOT_FOUND` / `IMPORT_FAILED` / `UNSUPPORTED_FORMAT`；
- `INVALID_ARGUMENT`：尺寸、向量、边 id、format/unit 冲突等；
- `BOOLEAN_FAILED` / `BOOLEAN_INVALID` / `EMPTY_RESULT`；`FILLET_FAILED` / `FILLET_INVALID`；`CHAMFER_FAILED` / `CHAMFER_INVALID`；`SECTION_FAILED` / `SECTION_INVALID` / `NO_SECTION`；`TRANSFORM_FAILED` / `TRANSFORM_INVALID`；`CLEAN_FAILED` / `CLEAN_INVALID`；`DISTANCE_FAILED`；
- `HASH_MISMATCH` / `HASH_UNAVAILABLE`：`expected_hash` 与当前 `topology_hash` 不符；`EMPTY_SHAPE`：对空形状 inspect/export；
- `LOAD_FAILED`（损坏的 `.brep`，`list` 的 `corrupt` 里给）、`STATE_CORRUPT` / `STATE_FAILED` / `SAVE_FAILED`；
- `TIMEOUT`（进程 60s、工具 75s）、`BACKEND_UNAVAILABLE`（OCP 没装 —— runner 现在会对 `BACKEND_UNAVAILABLE` 继续尝试下一个 Python 候选）、`TOO_MANY_SHAPES`。

## 验证

`npm test`：**30/30**（原 10 条全部保留 + 13 条 0.2.0 回归 + 6 条 0.2.1 verification 回归 + 1 条 0.2.2 精度回归；`node --test test/brep.test.mjs`，约 2.5 分钟，每个 op 一次 Python+OCP 启动）。

新回归覆盖：section 默认 origin / in-plane origin 不变 / 平移盒 / 切线 / NO_SECTION；filled 面积+环数+形心（box、flange z=3/10、重叠 compound 并集）；`fillet r=5.1` → `FILLET_INVALID` 且不占句柄；不相交 intersect → `EMPTY_RESULT`、cut 削光也空、空 `.brep` 句柄 inspect/export → `EMPTY_SHAPE`；delete 后句柄不复用 + `state.json` 计数/tombstone；损坏句柄进 `list.corrupt`；`topology_hash` 跨载入稳定、旧 hash 的 stale edge ids 被 `HASH_MISMATCH` 拒绝、正确 hash 成功（fillet 后 volume 5971.0962）、chamfer 也支持；1e-4/1e-8 小尺度体积/bbox/质心；STEP 单位回报、INCH 导出回读 6000、format 大写/别名、冲突/目录/未知单位报错、空文件报错；box / cylinder / flange 的 `detail:"geometry"` 与截断、`detail:"all"`、旧 summary 字段不变；`clean` 10→6 面、`distance` 间隙 1 与重叠 0。

原有 10 条：schema/渲染；box 精确 counts/volume/area/bbox/面边明细；transform 顺序；对齐圆柱 cut 的解析体积 `1000−π·2²·10`；fillet r=2 → 5974.24777960769, 7 faces 与 chamfer；截面 4 边/总长 60；STEP/BREP/IGES/STL 导出回读；list/delete/UNKNOWN_SHAPE/UNKNOWN_OP/FILE_NOT_FOUND；help；inspect limit 截断。

0.2.1 新增 6 条：flange z=6 肩面（filled 与 unfilled 都是 285.25661 / 8 环 / 8 边 / 1 region / `boundary_merged`，r=11 不再出现在边界；z=5.999/6.001 不变）；stacked z=10 肩面（80 / 1 环 / 4 边 / 1 region，z=9.999/10.001 不变）；大坐标（1e-8 尺度盒 translate [100,200,300] 的 bbox 宽/质心；box translate 1e8/1e9/1e10 的 bbox 宽=10、centroid=shift+5、默认 section.origin 与 bbox 中心一致）；大尺度 distance（scale 1e9、gap=1 → touching:false、显式 tolerance=2 → true、overlap→true、point_a≠point_b）；limit=1000 截断文本（"maximum (1000); no offset/paging"，limit 小仍 "raise limit"）；BSpline face 摘要（`test/fixtures/bspline-face.brep`：type=BSplineSurface, degree 3/3, poles 4/4, knots 2/2, rational false，不含 poles 数组）。另在 EMPTY_RESULT 测试里加：贴面 intersect 的 message 含 "no shared volume"、legacy 空句柄 `list` 里 `valid:false, empty:true` + warning。

0.2.2 新增 1 条：flange 的 `volume=11996.6113707044` / `area=6162.79947669412` / `edge_length=780.743302649857` 在 JSON 与 `inspect`/import 文本里都保留 ≥6 位小数（文本含 `volume=11996.611370`、`area=6162.799476`），且 box 的 6000 / 2200 / 240 仍为精确整数（无多余 `.000000`）。

每次 op 约 0.8–1.0 s（含 Python + OCP 启动；hash 计算对 flange 量级可忽略）。这个插件需要 OCP/OpenCASCADE；若 DSH 默认找到的 Python 没有 OCP，设置 `DSH_BREP_PYTHON` 到有 OCP 的解释器。

## 边界

- 单位：**STEP 读入后统一是 mm**（reader 换算，`units.file_units` 给文件原单位）；导出 STEP 默认 mm，可 `unit` 指定；BREP 无单位元数据；STL 按数值。
- 不是曲面建模/NURBS 编辑器、不是装配约束/运动学、不是 FEM/拓扑优化；这些是下一层。`detail:"geometry"` 对 BSpline 只给摘要，不 dump poles。
- 布尔/圆角失败（`*_FAILED`）或产生 invalid（`*_INVALID`）都会报错、不落盘；`valid` 来自 `BRepCheck_Analyzer`，不等于语义完美。
- 大拓扑的 `inspect` 用 `limit` 控制输出；`detail:"geometry"` 的三个列表各自最多 `limit` 项，`totals` 给全量。>1000 项目前仍无法通过 limit 看全（上限 1000，没有 offset/分页）；此时文本会明确说 “limit is at its maximum (1000); no offset/paging … cannot be shown”，不再让人 “raise limit”。
- `section` 的并集边界在肩面正常合并；若 `UnifySameDomain` 失败/面积变了/BRepCheck 不过，返回 `boundary_ambiguous:true` + `warning`，此时 `edge_length`/`loop_count` 仍可能含内部界面环（`area`/`centroid` 正确）——按 warning 处理，不要当周长。
- 多实体 `section` 仍是顺序 fuse（V7 性能未改）：180 个 solid 的 1080 面 STEP 约 20 s；solid 更多可能接近 60 s 超时。
- 句柄状态在 `state.json` + `sN.brep`；并发锁仍只在 Node 进程内（同一 state_dir 多进程同时写不保证），单进程 DSH 的并发调用已串行化。`state.json` 损坏时新建句柄会 `STATE_CORRUPT`（不静默降级复用号）；修复时不要把 `next` 调小，删掉它会连 tombstone 一起丢失（已删句柄号可能被重新分配）。
- 句柄保存在本机临时目录；不跨 session，也不跨 `DSH_BREP_STATE_DIR` 根目录。导出文件在你指定的路径。
- 没有 system prompt、没有门禁、没有“必须先调用”；工具在，随你调。

## 0.2.0 变更（相对 0.1.0，文件级）

- `worker.py`：infinite-plane section + bbox-center origin；validity/empty gates；state ledger + tombstones；topology_hash/expected_hash；`_num` 8 sig-digits；geometry inspect；`units`/`unit`；export format aliases；`clean`/`distance`；`filled` section；cone r1==r2 / torus validation；`warnings`-style imports error wording。
- `lib/tool.js`：description/args hint 更新；geometry/all 文本与 list corrupt 渲染；import units / export unit / section filled / clean / distance 文本；`vec(null)` → `n/a`。
- `lib/runner.js`：Python 候选对 `BACKEND_UNAVAILABLE` 继续回退。
- `test/brep.test.mjs`：+13 回归（23 total）；`test/fixtures/overlap-two.step` 新 fixture。
- `README.md`、`package.json`（0.2.0）、`locale/*.json`。

## 0.2.1 变更

- `worker.py`：`section` 肩面/台阶平面改为并集 2D region 边界口径（`Common` → `ShapeUpgrade_UnifySameDomain` → 取 region edges 作为返回 shape；filled 与「平面与平面 face 共面」的 unfilled 都走）；`boundary_merged` / `boundary_ambiguous` / `warning`；`_coord` 15 位有效数字用于 bbox/centroid/origin/所有点/方向，`_num` 8 位用于质量属性（0.2.2 起 `_num` 也为 15 位）；`_rescaled_centroid` 用新 bbox；`distance` 新阈值 + 可选 `tolerance` + 返回 `tolerance`；`_describe` 对空形状 `valid:false` + `empty:true`，`list.warnings` 加 EMPTY_SHAPE；`inspect` 响应带 `limit`；intersect 文案改 no shared volume。
- `lib/tool.js`：`limit=1000` 截断文案（maximum / no offset/paging）；`distance` 文本带 tolerance；section warning 显示；`truncatedHint` 帮助函数。
- `test/brep.test.mjs`：+6 条 0.2.1 回归（29 total）；原 EMPTY_RESULT 测试加贴面文案与 legacy 空 list 断言；新 `test/fixtures/bspline-face.brep`。
- `README.md`、`package.json`（0.2.1）。
- 未做：V5 旧 state 迁移提示、V7 多实体 fuse 性能；其余 0.2.0 局限仍有效。

## 0.2.2 变更（HardEval 校准：度量精度）

- `worker.py`：`NUM_SIGNIFICANT_DIGITS` 8 → **15**。`_num`（`float(f"{x:.15g}")`）现在把 `volume`/`area`/`edge_length`/`radius`/长度/角度等全部数值输出保留 15 位有效数字；`_coord` 仍 15 位。例：flange volume `11996.611 → 11996.6113707044`、area `6162.79947669412`、edge_length `780.743302649857`；真实 `47026.571722` 不再被舍成 `47026.572`；`6000`/`2200`/`60` 不变。
- `lib/tool.js`：`fmt` 删除 `toFixed(4)` 与 `toExponential(4)` 分支，改为 `Number(value.toPrecision(15)).toString()` —— 文本与 JSON 同精度（此前 JSON 是 8 位、文本更被 `toFixed(4)` 截成 4 位小数）。
- `test/brep.test.mjs`：+1 条 0.2.2 精度回归（30 total）；flange 旧 8 位精确断言改成 15 位 `approx`，BSpline area 同理。
- `package.json` → 0.2.2；`README.md` 精度口径更新。
- 0.2.2 未改 `section`/`distance`/`hash`/`state` 逻辑（`topology_hash` 仍是 7 位量化摘要，不受影响）。
