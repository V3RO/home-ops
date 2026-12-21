import hashlib
import json
import os
import ssl
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

sa = Path('/var/run/secrets/kubernetes.io/serviceaccount')
context = ssl.create_default_context(cafile=str(sa / 'ca.crt'))

def secret(namespace, name, data=None):
    url = f'https://kubernetes.default.svc/api/v1/namespaces/{namespace}/secrets'
    body = None
    if data is None:
        url += '/' + name
    else:
        body = json.dumps({'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': name}, 'data': data}).encode()
    req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + (sa / 'token').read_text().strip()})
    try:
        with urllib.request.urlopen(req, context=context, timeout=15) as response:
            return json.load(response)['data']
    except urllib.error.HTTPError as e:
        if data is None and e.code == 404:
            return None
        raise

# Use the upstream serializer and preserve existing signing pools on retries.
url = 'https://github.com/kagent-dev/substrate/releases/download/v1.1.0/kubectl-ate-linux-amd64'
with urllib.request.urlopen(url, timeout=90) as response:
    binary = response.read()
if hashlib.sha256(binary).hexdigest() != 'f5b976de5fd81b217776a983a2481fdb3f1de3be1b049e0f8d6c8af4bb40b98b':
    raise ValueError('kubectl-ate checksum mismatch')
cli = Path('/tmp/kubectl-ate')
cli.write_bytes(binary)
cli.chmod(0o700)
# Explicit kubeconfig for the CLI with a projected token file, no token copy.
config = Path('/tmp/ate-config')
config.write_text(json.dumps({'apiVersion': 'v1', 'kind': 'Config', 'current-context': 'local', 'clusters': [{'name': 'local', 'cluster': {'server': 'https://kubernetes.default.svc', 'certificate-authority': str(sa / 'ca.crt')}}], 'contexts': [{'name': 'local', 'context': {'cluster': 'local', 'user': 'job'}}], 'users': [{'name': 'job', 'user': {'tokenFile': str(sa / 'token')}}]}))
os.environ['KUBECONFIG'] = str(config)
pools = {'ate-system': ['actor-id-jwt-pool', 'actor-id-ca-pool', 'egress-mitm-ca-pool'], 'podcertificate-controller-system': ['service-dns-ca-pool', 'pod-identity-ca-pool', 'postgres-ca-pool']}
for ns, names in pools.items():
    for name in names:
        if secret(ns, name) is not None:
            continue
        cmd = ['make-jwt-pool', '--key-id=1'] if name == 'actor-id-jwt-pool' else ['make-ca-pool', '--ca-id=1', '--key-type=ECDSAP384']
        subprocess.run([str(cli), 'admin', *cmd, '--name=' + name, '--secret-namespace=' + ns], check=True)
if secret('ate-system', 'actor-id-ca-certs') is None:
    secret('ate-system', 'actor-id-ca-certs', {'ca.crt': secret('ate-system', 'actor-id-ca-pool')['tls.crt']})
