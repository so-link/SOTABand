"""Data 相关的 Pydantic 模型"""

from pydantic import BaseModel, Field


class ScanDirectoryRequest(BaseModel):
    """扫描目录"""
    path: str = ""


class GenerateDataSpecRequest(BaseModel):
    """NL + 目录信息 → MD 数据集描述"""
    description: str = ""
    directory_path: str = Field(default="", alias="directoryPath")
    files: list[dict] = Field(default_factory=list)

    model_config = {"populate_by_name": True}


class RegisterDatasetRequest(BaseModel):
    """注册数据集"""
    spec_md: str = Field(alias="specMd")
    dataset_id: str = Field(default="", alias="datasetId")
    dataset_name: str = Field(default="", alias="datasetName")
    data_path: str = Field(default="", alias="dataPath")
    source_files: list[str] = Field(default_factory=list, alias="sourceFiles")
    # 前端界面只持有 file_id，注册数据集时以 id 列表指定源文件（后端解析为路径）
    source_file_ids: list[str] = Field(default_factory=list, alias="sourceFileIds")
    file_count: int = 0
    total_size: int = 0
    formats: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)

    model_config = {"populate_by_name": True}


class MatchToolsRequest(BaseModel):
    """匹配数据集的可用工具"""
    dataset_id: str = Field(default="", alias="datasetId")
    request: str = ""  # 用户处理需求


class PreviewRequest(BaseModel):
    """预览数据集"""
    dataset_id: str = Field(default="", alias="datasetId")


class RemoveDatasetFilesRequest(BaseModel):
    """删除数据集内对象（文件或子目录），路径为数据集目录内的相对路径"""
    paths: list[str] = Field(default_factory=list)
