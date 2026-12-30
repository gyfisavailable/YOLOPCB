"""Targeted fixes for drawing records KiCad otherwise changes on load."""
import math


def svg_stroke(width, filled):
    value = float(width)
    if not math.isfinite(value) or value < 0 or 0 < value < 0.000001:
        raise ValueError('SVG 描边宽度必须为 0 或至少 0.000001 mm 的有限正数。')
    return 0.1 if value == 0 and not filled else value


def install_drawing_compat():
    from outline_compat import install_outline_compat
    install_outline_compat()
    import pcbnew
    from commands.board.outline import BoardOutlineCommands
    from commands import svg_import
    original_update = BoardOutlineCommands.update_graphic
    if getattr(original_update, '_yolopcb_drawing', False):return

    def update_graphic(self, params):
        # Validate before upstream changes layer/coordinates: rejection must
        # leave the existing drawing intact, even outside the desktop guard.
        if self.board and params.get('uuid'):
            item = next((x for x in self.board.GetDrawings() if self._item_uuid(x) == params['uuid']), None)
            if item is not None:
                if params.get('layer') is not None and self.board.GetLayerID(params['layer']) < 0:
                    return {'success': False, 'message': '图层不存在，未修改图形。'}
                if isinstance(item, pcbnew.PCB_SHAPE) and params.get('width') is not None:
                    width = float(params['width'])
                    scale = {'mm': 1000000, 'mil': 25400, 'inch': 25400000}.get(params.get('unit', 'mm'), 1000000)
                    zero_fill = width == 0 and item.IsSolidFill() and item.GetShape() in (
                        pcbnew.SHAPE_T_POLY, pcbnew.SHAPE_T_RECT, pcbnew.SHAPE_T_CIRCLE)
                    if not zero_fill and (not math.isfinite(width) or width <= 0 or int(width * scale) < 1):
                        return {'success': False, 'message': '未填充图形的线宽必须大于 0，且换算后至少为 1 nm；未修改图形。'}
        return original_update(self, params)

    original_poly = svg_import._build_gr_poly
    def build_poly(points, layer, stroke_width, filled):
        width = svg_stroke(stroke_width, filled)
        record = original_poly(points, layer, width, filled)
        # Only the newly generated record is adapted. Preserve point order,
        # UUIDs and unrelated file contents; six decimals retain nm precision.
        return record.replace(f'(width {width:.4f})', f'(width {width:.6f})').replace('(fill none)', '(fill no)')

    original_import = svg_import.import_svg_to_pcb
    def import_svg(pcb_path, svg_path, x_mm, y_mm, width_mm, layer='F.SilkS', stroke_width=0.0, filled=True):
        try:width = svg_stroke(stroke_width, filled)
        except (TypeError, ValueError) as error:return {'success': False, 'message': str(error)}
        result = original_import(pcb_path, svg_path, x_mm, y_mm, width_mm, layer, width, filled)
        if result.get('success'):
            result['strokeWidth'] = round(width, 6)
            if width != stroke_width:
                result.setdefault('warnings', []).append('未填充 SVG 需要描边，已使用 0.1 mm 线宽。')
        return result

    update_graphic._yolopcb_drawing = True
    BoardOutlineCommands.update_graphic = update_graphic
    svg_import._build_gr_poly = build_poly
    svg_import.import_svg_to_pcb = import_svg
