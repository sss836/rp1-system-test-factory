from reportlab.platypus import Paragraph


class Header(Paragraph):
    """Use fill and a thin stroke with the report's embedded Chinese font."""

    def draw(self):
        self.canv.saveState()
        text = self.canv.beginText()
        text.setTextRenderMode(2)
        self.canv.drawText(text)
        self.canv.setLineWidth(0.27)
        super().draw()
        self.canv.restoreState()
