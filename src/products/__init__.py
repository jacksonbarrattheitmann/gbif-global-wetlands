"""
Product registry (D1).

Products are discovered lazily from the modules listed in PRODUCT_MODULES. A
module that does not exist yet (another agent's product still in development) is
skipped, so new products can be dropped in by creating the module. Each module
must define exactly one `Product` subclass whose `name` equals its registry key.
"""

import importlib
import inspect
from typing import Any, Dict, List, Type

from loguru import logger

from products.base import PartitionContext, Product

# Registry key (config products.<key>) -> module path. Order = dispatch/aggregation order.
PRODUCT_MODULES: Dict[str, str] = {
    "main_2020": "products.main_2020",
    "sensitivity_2020": "products.sensitivity_2020",
    "annual_gwl_fcs30d": "products.annual_gwl_fcs30d",
    "ecoregion_point_export": "products.ecoregion_point_export",
    "uncertainty_bins": "products.uncertainty_bins",
}

__all__ = [
    "PRODUCT_MODULES",
    "PartitionContext",
    "Product",
    "available_products",
    "get_enabled_products",
    "get_product_class",
]


def get_product_class(name: str) -> Type[Product] | None:
    """
    Import the module for `name` and return its Product subclass, or None when the
    module does not exist.
    """
    module_path = PRODUCT_MODULES[name]
    try:
        module = importlib.import_module(module_path)
    except ModuleNotFoundError as exc:
        if exc.name == module_path:
            return None
        raise
    matches = [
        obj for _, obj in inspect.getmembers(module, inspect.isclass)
        if issubclass(obj, Product) and obj is not Product and obj.name == name
    ]
    if len(matches) != 1:
        raise ImportError(f"{module_path} must define exactly one Product subclass with name='{name}'")
    return matches[0]


def available_products() -> Dict[str, Type[Product]]:
    """Return all registry products whose module exists, in registry order."""
    found: Dict[str, Type[Product]] = {}
    for name in PRODUCT_MODULES:
        product_cls = get_product_class(name)
        if product_cls is not None:
            found[name] = product_cls
    return found


def get_enabled_products(config: Dict[str, Any], names: List[str] | None = None) -> List[Product]:
    """
    Instantiate the products enabled in config (optionally restricted to `names`).

    A product enabled in config whose module does not exist is reported with a
    warning and skipped.
    """
    products_cfg = config.get('products') or {}
    unknown = sorted(set(products_cfg) - set(PRODUCT_MODULES))
    if unknown:
        raise ValueError(f"Unknown product(s) in config: {', '.join(unknown)}")

    selected = list(PRODUCT_MODULES) if names is None else list(names)
    instances: List[Product] = []
    for name in selected:
        if name not in PRODUCT_MODULES:
            raise ValueError(f"Unknown product '{name}'")
        if not (products_cfg.get(name) or {}).get('enabled', False):
            continue
        product_cls = get_product_class(name)
        if product_cls is None:
            logger.warning(f"Product '{name}' is enabled in config but its module is not available; skipping.")
            continue
        instances.append(product_cls(config))
    return instances
