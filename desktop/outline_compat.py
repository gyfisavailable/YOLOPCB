"""Keep generated Edge.Cuts stable when KiCad loads the MCP's saved board."""


def install_outline_compat():
    import pcbnew
    from commands.board.outline import BoardOutlineCommands
    original = BoardOutlineCommands.add_board_outline
    if getattr(original, '_yolopcb_width', False):return

    def add_outline(self, params):
        before = {item.m_Uuid.AsString() for item in self.board.GetDrawings()} if self.board else set()
        result = original(self, params)
        if result.get('success'):
            # Upstream emits width=0 for every outline primitive. KiCad 10's
            # parser replaces it with 0.1 mm on load, breaking native/disk
            # verification. Set that width before upstream's guarded autosave.
            # Touch only the new outline; retain all existing drawing widths.
            for item in self.board.GetDrawings():
                if (isinstance(item, pcbnew.PCB_SHAPE) and item.GetLayer() == pcbnew.Edge_Cuts
                        and item.m_Uuid.AsString() not in before and item.GetWidth() == 0):
                    item.SetWidth(pcbnew.FromMM(0.1))
        return result

    add_outline._yolopcb_width = True
    BoardOutlineCommands.add_board_outline = add_outline
