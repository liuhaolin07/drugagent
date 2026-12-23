"""Bounded async-safe 2D molecular structure PNG renderer."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import io
from typing import Awaitable, Callable

from rdkit import Chem
from rdkit.Chem import Draw


def render_smiles_png(smiles: str, size: tuple[int, int] = (320, 240)) -> bytes:
    """Render a SMILES string into a crisp 2D PNG image."""
    molecule = Chem.MolFromSmiles(smiles)
    if molecule is None:
        raise ValueError("SMILES 解析失败")
    buffer = io.BytesIO()
    Draw.MolToImage(molecule, size=size).save(buffer, format="PNG")
    return buffer.getvalue()


class MoleculeImageRenderer:
    """Bounded LRU PNG cache with async PubChem lookup support."""

    def __init__(
        self,
        *,
        smiles_lookup: Callable[[str], Awaitable[str]] | None = None,
        maxsize: int = 256,
        size: tuple[int, int] = (320, 240),
    ):
        self._smiles_lookup = smiles_lookup
        self._maxsize = max(1, maxsize)
        self._size = size
        self._cache: OrderedDict[str, bytes] = OrderedDict()
        self._lock = asyncio.Lock()

    async def render(self, *, name: str | None = None, smiles: str | None = None) -> bytes:
        if smiles:
            cache_key = f"smi:{smiles}"
        elif name:
            cache_key = f"name:{name.strip().lower()}"
        else:
            raise ValueError("需要 name 或 smiles 参数")

        async with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                return cached

        structure = smiles
        if not structure:
            if self._smiles_lookup is None:
                raise RuntimeError("未配置分子名称查询服务")
            structure = await self._smiles_lookup(name or "")

        png_bytes = await asyncio.to_thread(render_smiles_png, structure, self._size)

        async with self._lock:
            self._cache[cache_key] = png_bytes
            self._cache.move_to_end(cache_key)
            while len(self._cache) > self._maxsize:
                self._cache.popitem(last=False)
        return png_bytes
