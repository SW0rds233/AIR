import unittest
from src.publication.references import format_reference
from src.publication.schemas import WritingPacket
from src.agents.writing import _manuscript_from_payload, finalise_manuscript, render_markdown
from src.publication.render_latex import render_latex

ARTICLE = {"source_id": "journal", "title": "Orthogonal codes", "authors": "John Smith, Jane Doe",
           "year": "2020", "venue": "Journal of Codes", "volume": "12", "issue": "2", "pages": "10-20",
           "doi": "https://doi.org/10.1000/test", "publication_status": "published",
           "publication_type": "journal-article", "publication_verified_by": "crossref",
           "locator": "abstract chars 0-30", "content_level": "abstract"}

class AcademicPublicationTest(unittest.TestCase):
    def test_reference_display_decodes_publisher_markup_without_changing_identity(self):
        record = dict(ARTICLE, title="Fish <i>versus</i> ships: x &lt; y", venue="Research &amp; Policy",
                      doi="10.1000/a&amp;b")
        entry = format_reference(record)
        self.assertIn("Fish versus ships: x < y[J]. Research & Policy", entry)
        self.assertIn("DOI:10.1000/a&amp;b.", entry)
        self.assertIn("<i>", record["title"])

    def test_table_reference_stays_with_table_in_manuscript_and_review(self):
        from src.agents.protocol import ContextPack
        from src.agents.review import _review_view
        from src.publication.schemas import Block, Manuscript, Section
        from src.research.schemas import ObjectRef

        block = Block(block_id="case-table", role="table", heading="案例对照", text="",
                      data={"header": ["案例"], "rows": [["试点"]]},
                      ref_kinds=["source"], refs=[ObjectRef(id="journal")])
        paper = Manuscript(sections=[Section(heading="案例", blocks=[block])])
        markdown = render_markdown(paper)
        self.assertIn("案例对照[1]", markdown)
        self.assertNotIn("\n[1]\n", markdown)
        self.assertIn(r"案例对照\cite{ref1}", render_latex(paper))
        reviewed = _review_view(ContextPack(objects={"manuscript": [paper.to_dict()]}))
        self.assertIn("案例对照[1]", reviewed["sections"][0]["blocks"][0]["text"])

    def draft(self, source):
        packet = WritingPacket(sources=[source])
        manuscript = _manuscript_from_payload({"sections": [{"heading": "Related work", "blocks": [
            {"text": "Smith studied orthogonal codes.", "ref_ids": [source["source_id"]]}]}]}, packet)
        finalise_manuscript(manuscript, packet)
        return manuscript

    def test_journal_reference_has_gbt_fields_not_internal_locator(self):
        entry = format_reference(ARTICLE)
        self.assertIn("Orthogonal codes[J]", entry)
        self.assertIn("2020, 12(2): 10-20", entry)
        self.assertIn("DOI:10.1000/test", entry)
        self.assertNotIn("定位", entry)

    def test_citations_are_integrated_into_the_paragraph(self):
        manuscript = self.draft(ARTICLE)
        md = render_markdown(manuscript)
        tex = render_latex(manuscript, references={"journal": format_reference(ARTICLE)})
        self.assertNotIn("依据:", md)
        self.assertNotIn("依据：", tex)
        self.assertIn("codes[1].", md)

    def test_unverified_preprint_cannot_enter_formal_bibliography(self):
        source = {**ARTICLE, "publication_status": "preprint", "publication_verified_by": "",
                  "url": "https://arxiv.org/abs/2401.12345", "doi": "10.48550/arXiv.2401.12345"}
        manuscript = self.draft(source)
        self.assertNotIn("[1]", render_markdown(manuscript))
        self.assertTrue(any(g.get("kind") == "ineligible_reference" for g in manuscript.gaps))
