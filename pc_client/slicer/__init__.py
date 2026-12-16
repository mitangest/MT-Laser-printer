"""PC 本地 40W 激光切片引擎（SVG / 位图 RLE / GRBL G-code / 内孔优先 + TSP / .mtjob 导出）。"""
from .material_presets import (
    CONTENT_TYPES,
    MATERIAL_PRESETS,
    MaterialProcess,
    generate_power_speed_test_grid,
    get_material_names,
    resolve_process,
)
from .svg_parser import VectorPath, parse_svg_file, parse_svg_string
from .gcode_parser import parse_gcode_file, parse_gcode_string
from .raster_slicer import (
    crop_pil_image,
    generate_bidir_calibration_pattern,
    normalize_crop_box,
    slice_composite_raster_items,
    slice_raster_image,
    slice_raster_rows,
)
from .path_opt import filter_and_merge_points, optimize_vector_paths
from .exporter import SliceLayerSpec, build_segments_from_layers, export_mtjob_file

__all__ = [
    "CONTENT_TYPES",
    "MATERIAL_PRESETS",
    "MaterialProcess",
    "VectorPath",
    "SliceLayerSpec",
    "generate_power_speed_test_grid",
    "generate_bidir_calibration_pattern",
    "get_material_names",
    "resolve_process",
    "parse_svg_file",
    "parse_svg_string",
    "parse_gcode_file",
    "parse_gcode_string",
    "crop_pil_image",
    "normalize_crop_box",
    "slice_raster_image",
    "slice_raster_rows",
    "slice_composite_raster_items",
    "filter_and_merge_points",
    "optimize_vector_paths",
    "build_segments_from_layers",
    "export_mtjob_file",
]
