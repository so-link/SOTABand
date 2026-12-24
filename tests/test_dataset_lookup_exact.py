"""数据集精确查找回归测试（api-data-get + Agent _pick_dataset_id）。

核心原则：宁可追问用户，绝不替用户猜数据集。
数据处理工具一旦模糊匹配猜错数据集，会用错数据产出错误结果还报告成功——
这是不可接受的失败模式。因此相似/片段名称一律不命中，重名返回歧义信号。

全部用 monkeypatch 隔离注册表读取，不碰真实用户目录。
"""

import pytest

pytestmark = pytest.mark.unit


# ── ApiDataGet.call() ──────────────────────────────────────────────

@pytest.fixture
def api_data(monkeypatch):
    """把 _load_visible_datasets 替换为可控的假数据。"""
    from core.api.implementations import api_data

    state = {"visible": [], "all": []}
    monkeypatch.setattr(
        api_data, "_load_visible_datasets",
        lambda: (state["visible"], state["all"], "u1"),
    )
    return api_data, state


def _ds(id, name, owner="u1"):
    return {"id": id, "name": name, "data_path": f"/data/{id}", "owner": owner}


def test_get_by_name_unique(api_data):
    mod, state = api_data
    state["visible"] = [_ds("rawgouqi_1795340961", "rawgouqi")]
    r = mod.ApiDataGet.call(name="rawgouqi")
    assert r["dataset"]["id"] == "rawgouqi_1795340961"
    assert "error" not in r


def test_get_by_id_after_agent_resolution(api_data):
    """Agent 把 name 解析成 id 后传给工具，工具拿 id 必须能查到。"""
    mod, state = api_data
    state["visible"] = [_ds("rawgouqi_1795340961", "rawgouqi")]
    r = mod.ApiDataGet.call(name="rawgouqi_1795340961")
    assert r["dataset"]["id"] == "rawgouqi_1795340961"


def test_get_by_name_ambiguous_returns_candidates(api_data):
    """重名不静默取第一个，返回候选让上层追问。"""
    mod, state = api_data
    state["visible"] = [
        _ds("ds_001", "rawgouqi"),
        _ds("ds_002", "rawgouqi"),
    ]
    r = mod.ApiDataGet.call(name="rawgouqi")
    assert r["dataset"] is None
    assert r["error"] == "ambiguous"
    assert {c["id"] for c in r["candidates"]} == {"ds_001", "ds_002"}


def test_get_similar_name_not_matched(api_data):
    """防模糊回归：相似名称不命中，绝不猜。"""
    mod, state = api_data
    state["visible"] = [_ds("ds_001", "rawgouqi")]
    for query in ("rawgou", "gouqi", "raw_gouqi", "rawgouqi2", "枸杞"):
        r = mod.ApiDataGet.call(name=query)
        assert r["dataset"] is None and r["error"] == "not_found", query


def test_get_not_found(api_data):
    mod, state = api_data
    state["visible"] = [_ds("ds_001", "rawgouqi")]
    r = mod.ApiDataGet.call(name="nonexistent")
    assert r["dataset"] is None and r["error"] == "not_found"


def test_get_foreign_dataset_not_accessible(api_data):
    """跨用户隔离：全库有但不属于当前用户 → 明确无权访问。"""
    mod, state = api_data
    state["visible"] = []
    state["all"] = [_ds("ds_999", "secret_data", owner="other")]
    r = mod.ApiDataGet.call(name="secret_data")
    assert r["dataset"] is None and r["error"] == "not_found"
    assert "无权访问" in r["message"]


def test_get_empty_name(api_data):
    mod, state = api_data
    r = mod.ApiDataGet.call(name="")
    assert r["dataset"] is None and r["error"] == "not_found"


# ── Agent._pick_dataset_id() ───────────────────────────────────────

@pytest.fixture
def agent_cls(monkeypatch):
    """把静态读 read_merged_entries 替换为可控假数据，并加载 InteractiveAgent。"""
    import core.resource.registry.data_registry as dr
    from resources.agents.implementations.interactive_agent.agent import InteractiveAgent

    state = {"entries": []}
    monkeypatch.setattr(dr, "read_merged_entries", lambda: state["entries"])
    return InteractiveAgent, state


def test_pick_by_id(agent_cls):
    cls, state = agent_cls
    state["entries"] = [_ds("ds_001", "rawgouqi")]
    mid, status, _ = cls._pick_dataset_id("ds_001")
    assert mid == "ds_001" and status == "ok"


def test_pick_dataset_ref_token(agent_cls):
    """前端数据集引用凭证 dataset:<id> 等价于数据集 id（只剥平台前缀）。"""
    cls, state = agent_cls
    state["entries"] = [_ds("ds_001", "rawgouqi")]
    mid, status, _ = cls._pick_dataset_id("dataset:ds_001")
    assert mid == "ds_001" and status == "ok"


def test_pick_dataset_file_token_not_widened(agent_cls):
    """数据集内文件凭证不映射到父数据集（避免静默把某个文件升级成整个数据集）。"""
    cls, state = agent_cls
    state["entries"] = [_ds("ds_001", "rawgouqi")]
    mid, status, _ = cls._pick_dataset_id("dataset:ds_001/exp.csv")
    assert mid is None and status == "not_found"


def test_pick_by_name_unique(agent_cls):
    cls, state = agent_cls
    state["entries"] = [_ds("rawgouqi_1795340961", "rawgouqi")]
    mid, status, _ = cls._pick_dataset_id("rawgouqi")
    assert mid == "rawgouqi_1795340961" and status == "ok"


def test_pick_ambiguous_returns_candidates(agent_cls):
    """重名不静默取第一个，返回 ambiguous + 候选（格式 name/id）。"""
    cls, state = agent_cls
    state["entries"] = [_ds("ds_001", "rawgouqi"), _ds("ds_002", "rawgouqi")]
    mid, status, cands = cls._pick_dataset_id("rawgouqi")
    assert mid is None and status == "ambiguous"
    assert {c["id"] for c in cands} == {"ds_001", "ds_002"}
    assert all("name" in c and "id" in c for c in cands)


def test_pick_similar_name_not_selected(agent_cls):
    """防模糊回归：相似输入不自动选中，但可出现在候选提示里。"""
    cls, state = agent_cls
    state["entries"] = [_ds("ds_001", "rawgouqi")]
    for query in ("rawgou", "gouqi", "raw_gouqi", "rawgouqi2", "枸杞"):
        mid, status, cands = cls._pick_dataset_id(query)
        assert mid is None and status == "not_found", query
        # 相似名可出现在候选（仅提示），但绝不能被选中
        assert all(c["id"] != "ds_001" or mid is None for c in cands)


def test_pick_not_found(agent_cls):
    cls, state = agent_cls
    state["entries"] = [_ds("ds_001", "rawgouqi")]
    mid, status, cands = cls._pick_dataset_id("nonexistent")
    assert mid is None and status == "not_found"
    assert cands == []


def test_pick_empty(agent_cls):
    cls, state = agent_cls
    state["entries"] = [_ds("ds_001", "rawgouqi")]
    mid, status, cands = cls._pick_dataset_id("")
    assert mid is None and status == "not_found" and cands == []


def test_pick_fuzzy_candidates_limited_and_sorted(agent_cls):
    """模糊候选最多 5 条，且按相似度降序。"""
    cls, state = agent_cls
    state["entries"] = [
        _ds("ds_1", "rawgouqi"), _ds("ds_2", "rawgouqi2"),
        _ds("ds_3", "rawgouqi_01"), _ds("ds_4", "gouqi_raw"),
        _ds("ds_5", "raw_gouqi"), _ds("ds_6", "gouqi"),
        _ds("ds_7", "fgouqif"), _ds("ds_8", "rawgouqixxx"),
    ]
    mid, status, cands = cls._pick_dataset_id("rawgouqi")
    assert mid == "ds_1" and status == "ok"  # 精确命中优先
    mid, status, cands = cls._pick_dataset_id("rawgouqiX")
    assert mid is None and status == "not_found"
    assert len(cands) <= 5
    sims = [cls._similarity(c["name"], "rawgouqiX") for c in cands]
    assert sims == sorted(sims, reverse=True)


def test_dataset_hint_format(agent_cls):
    """提示格式：区分重名/未找到，候选为 名称 : id，引导去数据空间查。"""
    cls, _ = agent_cls
    hint = cls._dataset_hint("gouqi", "not_found", [
        {"name": "枸杞数据集", "id": "ds_001"},
        {"name": "rawgouqi", "id": "ds_002"},
    ])
    assert "没有找到" in hint
    assert "名称 : id" in hint
    assert "枸杞数据集 : ds_001" in hint
    assert "数据空间" in hint

    hint2 = cls._dataset_hint("rawgouqi", "ambiguous", [
        {"name": "rawgouqi", "id": "ds_001"},
        {"name": "rawgouqi", "id": "ds_002"},
    ])
    assert "多个" in hint2 and "id" in hint2
    assert "ds_001" in hint2 and "ds_002" in hint2


# ── Agent._absolute_dataset_dir()（数据集参数的路径形态） ────────────

def test_absolute_dataset_dir_accepts(tmp_path):
    """绝对路径目录原样采纳：工具规格写明支持「名称 / id / 绝对路径」。"""
    from resources.agents.implementations.interactive_agent.agent import InteractiveAgent
    assert InteractiveAgent._absolute_dataset_dir(str(tmp_path)) == str(tmp_path)


def test_absolute_dataset_dir_rejects_non_dir_inputs():
    """名称、相对路径、空值都不算路径形态，交回注册表精确匹配。"""
    from resources.agents.implementations.interactive_agent.agent import InteractiveAgent
    for value in ("rawgouqi", "ds_001", "./data", "", None):
        assert InteractiveAgent._absolute_dataset_dir(value) is None, value


def test_path_param_detection_excludes_logical_ids():
    """provider / model / dataset 是逻辑标识，不能按文件路径处理。

    回归：provider 的说明里写了"支持图像理解"，命中「图像」关键词，用户
    回 "deepseek" 时被要求去找一个叫 deepseek 的文件或数据集。
    """
    from resources.agents.implementations.interactive_agent.agent import InteractiveAgent

    assert InteractiveAgent._is_path_param(
        {"name": "provider", "type": "string", "desc": "支持图像理解的视觉模型服务商"}) is False
    assert InteractiveAgent._is_path_param(
        {"name": "model", "type": "string", "desc": "权重文件路径"}) is False
    assert InteractiveAgent._is_path_param(
        {"name": "dataset", "type": "string", "desc": "数据集目录"}) is False
    # 真正的路径参数仍要识别出来
    assert InteractiveAgent._is_path_param(
        {"name": "input_file", "type": "string", "desc": "输入文件"}) is True


def test_path_param_detection_ignores_object_nouns_and_non_string_types():
    """说明文字里提到图像/文件/CSV 不等于该参数是路径。

    回归：rice-grain-image-generator 的 sample_ids 说明为「要生成图像的
    样本 ID，多个用英文逗号分隔，如 c201,c202」，命中「图像」被误判为
    路径参数；用户答 `c201` 后被要求找文件，回退查数据集又报「没有找到
    名为 c201 的数据集」。
    """
    from resources.agents.implementations.interactive_agent.agent import InteractiveAgent as A

    sample_ids = {"name": "sample_ids", "type": "string",
                  "desc": "要生成图像的样本 ID，多个用英文逗号分隔，如 c201,c202"}
    assert A._is_path_param(sample_ids) is False
    # 同一工具的真实路径参数仍要识别
    assert A._is_path_param({"name": "genotype_csv", "type": "string",
                             "desc": "基因型 CSV 文件路径；默认使用模型目录中的数据"}) is True
    assert A._is_path_param({"name": "model_dir", "type": "string",
                             "desc": "已训练模型权重及预处理器所在目录"}) is True
    assert A._is_path_param({"name": "output_dir", "type": "string",
                             "desc": "输出图片目录，默认使用平台下载目录"}) is True

    # 非字符串标量与逻辑/计数/枚举形态一律不是路径
    assert A._is_path_param({"name": "n", "type": "int", "desc": "需要生成的图片数量"}) is False
    assert A._is_path_param({"name": "n_images", "type": "integer",
                             "desc": "每个样本生成的图像数量，1 至 4"}) is False
    assert A._is_path_param({"name": "image_size", "type": "list",
                             "desc": "输出图像的尺寸（宽度, 高度），单位像素"}) is False
    assert A._is_path_param({"name": "register_output", "type": "bool",
                             "desc": "导出文件时可选登记到平台数据空间"}) is False
    assert A._is_path_param({"name": "dedupe", "type": "bool",
                             "desc": "按文件字节 sha256 精确去重"}) is False
    assert A._is_path_param({"name": "dataset_name", "type": "string",
                             "desc": "数据集名称，通过【获取数据集信息】获取图片目录"}) is False
    assert A._is_path_param({"name": "model_name", "type": "string",
                             "desc": "已注册的 LSTM 模型名称，工具将通过【获取模型信息】获取其存储路径"}) is False
    assert A._is_path_param({"name": "format", "type": "string",
                             "desc": "markdown / latex / bibtex / docx / pdf / bundle"}) is False

    # 真实路径参数（含 list 形态与仅靠 desc 路径语义识别的）保持识别
    assert A._is_path_param({"name": "image_path", "type": "string",
                             "desc": "待检测图片的文件路径"}) is True
    assert A._is_path_param({"name": "file", "type": "string",
                             "desc": "输入图片的文件路径"}) is True
    assert A._is_path_param({"name": "voice", "type": "string",
                             "desc": "输入音频文件的路径（支持 WAV、MP3 等常见格式）"}) is True
    assert A._is_path_param({"name": "input", "type": "string",
                             "desc": "输入 VCF 文件路径，支持 .vcf 或 .vcf.gz 格式"}) is True
    assert A._is_path_param({"name": "material_paths", "type": "list",
                             "desc": "本机材料文件路径"}) is True
    assert A._is_path_param({"name": "source_path", "type": "string",
                             "desc": "本地源码目录"}) is True
    assert A._is_path_param({"name": "dir", "type": "string",
                             "desc": "目标文件夹路径"}) is True
    # file_/dir_ 强路径前缀不被 _list$ 后缀误杀
    assert A._is_path_param({"name": "file_list", "type": "list",
                             "desc": "输入文件路径列表"}) is True
    assert A._is_path_param({"name": "dir_list", "type": "string",
                             "desc": "目录路径列表"}) is True
    assert A._is_path_param({"name": "item_list", "type": "list",
                             "desc": "条目列表"}) is False

    # 显式 format 元数据优先于启发式
    assert A._is_path_param({"name": "x", "type": "string", "format": "path",
                             "desc": "任意说明"}) is True
    assert A._is_path_param({"name": "y", "type": "string", "format": "text",
                             "desc": "文件路径"}) is False


def test_answer_params_accepts_sample_id_as_plain_string():
    """用户答 `c201` 应直接写入 sample_ids，而不是走路径/数据集查找分支。"""
    import asyncio

    from resources.agents.implementations.interactive_agent.agent import InteractiveAgent

    agent = InteractiveAgent.__new__(InteractiveAgent)
    param = {"name": "sample_ids", "type": "string", "required": True,
             "desc": "要生成图像的样本 ID，多个用英文逗号分隔，如 c201,c202"}
    out = asyncio.run(agent._extract_answer_params("c201", "rice-grain-image-generator", param))
    assert out == {"sample_ids": "c201"}
