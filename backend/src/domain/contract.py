"""Input contract for 客渡跳板潮相标定."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-ramp-phase'
TITLE = '客渡跳板潮相标定'
METHOD = '傅里叶谐波编码'
TEAM = '芦港短渡运营站靠泊班'
WORKFLOW = '靠泊时记录潮相分钟和跳板高度。同一个潮周期首尾在原表中相距最远，风浪会留下孤立摆动，轮班人员难以按潮相核对跳板量程。'
DOWNSTREAM = '向靠泊交班程序提供周期特征、基准高度、观测残差和过量程复查名单。'
RESOURCE = 'ramp-cycles'
SAMPLE_FILE = 'ramp-calibration-pier2.csv'
MIN_ROWS = 35


PRIMARY_OUTPUT = 'phase_sin_1'


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    tide_minute: int = Field(ge=0, le=744)
    ramp_height_cm: float = Field(ge=0, le=400)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    harmonics: int = Field(3, ge=1, le=6)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    return rows
