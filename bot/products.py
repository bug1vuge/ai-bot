"""Каталог товаров для продаж на сайте.

Каталог лежит в products.json в корне проекта (хранится в git и выкладывается вместе с кодом). Цена всегда
берётся отсюда, а не из запроса браузера: сайт присылает только идентификатор товара.

Формат:
{
  "products": [
    {"id": "main", "title": "ИИ без тёмного леса", "price": 1490, "file": "main.pdf",
     "filename": "ИИ без тёмного леса.pdf", "kind": "guide"},
    {"id": "all", "title": "Всё включено", "price": 6990, "kind": "bundle", "items": ["main", "smm", ...]},
    {"id": "start", "title": "Старт", "price": 1990, "kind": "bundle", "items": ["main"], "choose": "niche"}
  ]
}

kind: guide — отдельный гайд с файлом; bundle — набор гайдов. У набора с "choose": "niche"
покупатель выбирает одну методичку из гайдов с "group": "niche" — она добавляется к items.
"""
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


class CatalogError(ValueError):
    pass


@dataclass(frozen=True)
class Product:
    id: str
    title: str
    price: int
    kind: str = "guide"
    file: str = ""
    filename: str = ""
    group: str = ""
    items: tuple[str, ...] = ()
    choose: str = ""
    active: bool = True

    @property
    def price_str(self) -> str:
        return f"{self.price:.2f}"


@dataclass
class Catalog:
    products: dict[str, Product] = field(default_factory=dict)
    files_dir: Path = Path(".")

    @classmethod
    def load(cls, path: Path, files_dir: Path) -> "Catalog":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls({}, files_dir)
        except (OSError, ValueError) as e:
            raise CatalogError(f"{path}: не читается как JSON ({e})") from None
        items = data.get("products") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise CatalogError(f"{path}: нужен объект с массивом products")
        products: dict[str, Product] = {}
        for raw in items:
            if not isinstance(raw, dict):
                raise CatalogError(f"{path}: каждый товар — объект")
            pid = str(raw.get("id", ""))
            if not ID_RE.match(pid):
                raise CatalogError(f"{path}: некорректный id товара «{pid}» (латиница, цифры, дефис)")
            if pid in products:
                raise CatalogError(f"{path}: товар {pid} указан дважды")
            price = raw.get("price")
            if not isinstance(price, int) or price < 1:
                raise CatalogError(f"{path}: у товара {pid} цена должна быть целым числом рублей больше нуля")
            kind = str(raw.get("kind", "guide"))
            if kind not in {"guide", "bundle"}:
                raise CatalogError(f"{path}: у товара {pid} kind должен быть guide или bundle")
            products[pid] = Product(
                id=pid, title=str(raw.get("title") or pid)[:120], price=price, kind=kind,
                file=str(raw.get("file", "")), filename=str(raw.get("filename") or raw.get("file", "")),
                group=str(raw.get("group", "")), items=tuple(str(x) for x in raw.get("items", [])),
                choose=str(raw.get("choose", "")), active=bool(raw.get("active", True)))
        catalog = cls(products, files_dir)
        catalog._check()
        return catalog

    def _check(self) -> None:
        for p in self.products.values():
            if p.kind == "guide":
                if not p.file or "/" in p.file or "\\" in p.file or p.file.startswith("."):
                    raise CatalogError(f"У гайда {p.id} нужно имя файла без папок (поле file)")
            else:
                for item in p.items:
                    if self.products.get(item, Product("", "", 1, kind="bundle")).kind != "guide":
                        raise CatalogError(f"Набор {p.id}: «{item}» — не гайд из каталога")
                if p.choose and p.choose not in {g.group for g in self.guides()}:
                    raise CatalogError(f"Набор {p.id}: нет гайдов группы «{p.choose}» для выбора")
                if not p.items and not p.choose:
                    raise CatalogError(f"Набор {p.id} пустой")

    def guides(self) -> list[Product]:
        return [p for p in self.products.values() if p.kind == "guide"]

    def missing_files(self) -> list[str]:
        return [p.file for p in self.guides() if p.active and not (self.files_dir / p.file).is_file()]

    def resolve(self, product_id: str, choice: str | None = None) -> tuple[Product, list[str]]:
        """Товар и список гайдов, которые покупатель получит. CatalogError — товара нет или выбор неверный."""
        product = self.products.get(product_id)
        if product is None or not product.active:
            raise CatalogError("Товар не найден")
        if product.kind == "guide":
            return product, [product.id]
        items = list(product.items)
        if product.choose:
            pick = self.products.get(choice or "")
            if pick is None or pick.kind != "guide" or pick.group != product.choose or not pick.active:
                raise CatalogError("Выберите методичку для набора")
            if pick.id not in items:
                items.append(pick.id)
        return product, items

    def path_of(self, guide_id: str) -> Path | None:
        p = self.products.get(guide_id)
        return self.files_dir / p.file if p and p.kind == "guide" else None

    def public(self) -> list[dict]:
        return [{"id": p.id, "title": p.title, "price": p.price, "kind": p.kind}
                for p in self.products.values() if p.active]
