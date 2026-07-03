from types import SimpleNamespace

from cloud_guard.collectors.aliyun import AliyunCollector


def test_bucket_info_accepts_current_oss2_result_shape() -> None:
    result = SimpleNamespace(
        location="oss-cn-beijing",
        storage_class="Standard",
        data_redundancy_type="LRS",
    )

    assert AliyunCollector._bucket_info(result) is result


def test_bucket_info_accepts_legacy_nested_result_shape() -> None:
    bucket = SimpleNamespace(
        location="oss-cn-beijing",
        storage_class="Standard",
        data_redundancy_type="LRS",
    )

    assert AliyunCollector._bucket_info(SimpleNamespace(bucket=bucket)) is bucket
