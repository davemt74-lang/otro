"""Verify an explicit local language model at each use, without pulling models.

A tag, the agent preference and a manual turn are not proof that a different
job actually ran locally. Require installed GGUF metadata, chat capability,
the provider response and a matching loaded digest. Trust the owner's local
Ollama service; this is not remote attestation.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import time

import httpx

from . import providers
from .adaptive_model_inventory_v1 import valid_model_id


def require(ok):
    if not ok:
        raise providers.ProviderError("The requested local model could not be verified. No fallback was used.")


def name_ok(model):
    return bool(valid_model_id(model) and not re.search(r"(?:^|[.:/_-])cloud(?:$|[.:/_-])",model,re.I))


def local(item):
    return isinstance(item,dict) and not any(item.get(k) for k in
        ("remote_host","remote_model","remote","cloud","cloud_model","hosted"))


def _get(client, path, **kwargs):
    try:
        r=client.post(path,**kwargs) if kwargs else client.get(path)
        r.raise_for_status()
        data=r.json()
    except (httpx.HTTPError,ValueError):
        raise providers.ProviderError("Local model service is unavailable.") from None
    require(local(data))
    return data


def _tag(client, name, path):
    tags=_get(client,path).get("models")
    require(isinstance(tags,list))
    hits=[x for x in tags if isinstance(x,dict) and name in (x.get("name"),x.get("model"))]
    require(len(hits)==1)
    item=hits[0]
    require(local(item) and item.get("name",name)==name and item.get("model",name)==name)
    capabilities=item.get("capabilities")
    if path=="/api/tags" and capabilities is not None:
        require(isinstance(capabilities,list) and "completion" in capabilities)
    digest=item.get("digest")
    require(type(digest) is str and re.fullmatch(r"(?:sha256:)?[a-f0-9]{64}",digest))
    require(type(item.get("size")) is int and item["size"]>0)
    return digest.removeprefix("sha256:")


def _show(client, model):
    data=_get(client,"/api/show",json={"model":model})
    details=data.get("details")
    caps=data.get("capabilities")
    require(local(details) and details.get("format")=="gguf" and isinstance(caps,list)
            and "completion" in caps and isinstance(data.get("model_info"),dict) and data["model_info"])
    return "tools" in caps


def _client(url):
    return httpx.Client(base_url=url,timeout=2,trust_env=False,follow_redirects=False)


def selectable(provider, models):
    """Bound inventory checks. Do not execute, download or select any model."""
    if provider.get("enabled") is not True:
        return []
    result=[]
    until=time.monotonic()+4
    with _client(providers.normalize_loopback_url(provider["base_url"])) as client:
        for item in models:
            model=item.get("model")
            if time.monotonic()>=until:
                break
            if not name_ok(model):
                continue
            try:
                _tag(client,model,"/api/tags")
                _show(client,model)
                result.append(model)
            except providers.ProviderError:
                continue
    return result


@dataclass(frozen=True)
class Route:
    model: str
    url: str
    digest: str
    tools: bool
    use_default: bool

    @classmethod
    def resolve(cls, request, *, expected_url=None):
        require(type(request) is dict and set(request)=={"provider","model"} and request["provider"]=="ollama")
        provider=providers.get_ollama()
        require(provider.get("enabled") is True)
        default=request["model"] is None
        model=provider.get("model") if default else request["model"]
        require(name_ok(model))
        url=providers.normalize_loopback_url(provider["base_url"])
        # A selected turn must not probe a different endpoint after settings change.
        require(expected_url is None or url==expected_url)
        with _client(url) as c:
            digest=_tag(c,model,"/api/tags")
            tools=_show(c,model)
        return cls(model,url,digest,tools,default)

    def current(self):
        require(self==self.resolve({"provider":"ollama","model":None if self.use_default else self.model},
                                   expected_url=self.url))

    def generate(self,messages,tools=None,cancellation_token=None):
        self.current()
        require(not tools or self.tools)
        generated=providers._generate_ollama_step(
            {"base_url":self.url},self.model,messages,tools,cancellation_token,exact_local=True)
        require(generated.get("model")==self.model and generated.get("provider")=="ollama")
        self.current()
        with _client(self.url) as client:
            require(_tag(client,self.model,"/api/ps")==self.digest)
        return generated

    def receipt(self,usage):
        return dict(requested_provider="ollama",requested_model=self.model,
                    provider="ollama",model=self.model,compute_source="homeserver_local",
                    fallback=False,cloud_tokens_debited=0,usage=usage)
