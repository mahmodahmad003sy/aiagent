"""Menu and footer text is told apart from page content, and nothing of either is lost."""
import unittest

from open_webui.utils.widget_shared_text import SharedText

MENU = ['Home', 'Projects', 'Phone 123']
FOOTER = ['Contact', 'Phone 123', 'All rights reserved']


def page(*body, menu=MENU, footer=FOOTER):
    return '\n'.join([*menu, *body, *footer])


def lines(shared, pages):
    texts = [shared.body(url) for url in pages] + list(shared.documents.values())
    return {line for text in texts for line in text.splitlines()}


class SharedTextTests(unittest.TestCase):
    def test_menu_and_footer_get_one_document_and_leave_the_pages(self):
        pages = {f'/p{i}': page(f'Text {i}') for i in range(8)}
        shared = SharedText(pages)
        self.assertEqual(shared.body('/p3'), 'Text 3')
        self.assertEqual(shared.documents, {'/p0': '\n'.join([*MENU, 'Contact', 'All rights reserved'])})

    def test_fact_many_pages_have_above_the_footer_stays_on_every_page(self):
        # 12 of 80 pages end with the same technology, but after a different text, so it is not part of the footer.
        # Line counting alone would take it away.
        pages = {f'/p{i}': page(f'Text {i}', 'Laravel', f'Year {i}') for i in range(6)}
        pages |= {f'/q{i}': page(f'Text q{i}', 'Laravel') for i in range(6)}
        pages |= {f'/r{i}': page(f'Text r{i}') for i in range(68)}
        shared = SharedText(pages)
        self.assertTrue(all('Laravel' in shared.body(url) for url in pages if url[1] in 'pq'))

    def test_short_run_is_a_fact_and_not_a_footer(self):
        pages = {f'/p{i}': page(f'Book {i}', 'In stock', menu=[], footer=[]) for i in range(8)}
        shared = SharedText(pages)
        self.assertEqual(shared.body('/p3'), 'Book 3\nIn stock')
        self.assertEqual(shared.documents, {})

    def test_every_language_keeps_its_own_contact_text(self):
        german = ['Start', 'Projekte', 'Telefon 123']
        pages = {'/': page('Welcome')} | {f'/p{i}': page(f'Text {i}') for i in range(9)}
        pages |= {f'/de/p{i}': page(f'Inhalt {i}', menu=german) for i in range(10)}
        shared = SharedText(pages)
        self.assertEqual(set(shared.documents), {'/', '/de/p0'})
        self.assertIn('Telefon 123', shared.documents['/de/p0'])

    def test_no_line_of_the_website_is_lost(self):
        pages = {'/': page('Welcome', footer=['Only here', *FOOTER])} | {f'/p{i}': page(f'Text {i}') for i in range(9)}
        pages |= {'/empty': page(), '/other': 'Nothing in common'}
        shared = SharedText(pages)
        self.assertEqual(lines(shared, pages), {line for text in pages.values() for line in text.splitlines()})

    def test_small_website_is_left_as_it_is(self):
        pages = {f'/p{i}': page(f'Text {i}') for i in range(4)}
        shared = SharedText(pages)
        self.assertEqual({url: shared.body(url) for url in pages}, pages)
        self.assertEqual(shared.documents, {})


if __name__ == '__main__':
    unittest.main()
