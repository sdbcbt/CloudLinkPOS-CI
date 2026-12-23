"""回源只接受运维配置中明确授权的主机，不从构建收据或触发参数选择目标。"""
import json
import os
from pathlib import Path
import re


def config():
    return json.loads(Path(__file__).with_name('ghcr-delivery-hosts.json').read_text(encoding='utf-8'))


def registry_host(*, required=True):
    host = os.environ.get('REGISTRY_HOST')
    if host is None and not required:
        # 小程序等非镜像任务只导入脚本检出源码，不应发起镜像请求。
        host = config()['allowed'][0]
    if not host:
        raise ValueError('OCI_DELIVERY_REGISTRY_HOST_MISSING')
    configured = os.environ.get('REGISTRY_ALLOWED_HOSTS', '')
    allowed = configured.split(',') if configured else config()['allowed']
    if host not in allowed or len(host) > 253 or not re.fullmatch(
            r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', host):
        raise ValueError('OCI_DELIVERY_REGISTRY_HOST_INVALID')
    return host
