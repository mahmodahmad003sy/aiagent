import unittest

from open_webui.utils.widget_crawl_duplicates import CONFIRM_PAGES, DuplicatePages

S = 'https://site.test'
MENU = '\n'.join(f'menu {i}' for i in range(20))


def text(name: str) -> str:
    return f'{MENU}\n{name} title\n{name} body'


class DuplicatePagesTests(unittest.TestCase):
    def learn(self, pages: DuplicatePages, count: int, section: str = 'projects'):
        for i in range(count):
            pages.add(f'{S}/{section}/{i}?from=Home', text(f'{section} {i}'))
            pages.add(f'{S}/{section}/{i}?from=Menu&id={i}', text(f'{section} {i}'))

    def test_learns_parameters_that_never_change_the_page(self):
        pages = DuplicatePages()
        self.learn(pages, CONFIRM_PAGES - 1)
        pages.add(f'{S}/projects/new?from=Home', text('new'))
        self.assertFalse(pages.known(f'{S}/projects/new?from=Menu&id=9'))
        self.learn(pages, CONFIRM_PAGES)
        self.assertTrue(pages.known(f'{S}/projects/new?from=Menu&id=9'))
        # A page that was not crawled under any address is never skipped.
        self.assertFalse(pages.known(f'{S}/projects/other?from=Menu'))

    def test_a_parameter_that_changes_one_page_is_kept_in_that_section_only(self):
        pages = DuplicatePages()
        self.learn(pages, CONFIRM_PAGES)
        self.learn(pages, CONFIRM_PAGES, 'services')
        pages.add(f'{S}/services/list?id=1', text('first'))
        self.assertIsNone(pages.add(f'{S}/services/list?id=2', text('second')))
        self.assertFalse(pages.known(f'{S}/services/list?id=3'))
        self.assertTrue(pages.known(f'{S}/services/list?id=1&from=Menu'))
        self.assertTrue(pages.known(f'{S}/projects/0?from=Home&id=0'))

    def test_copy_with_a_missing_block_is_a_duplicate_but_an_almost_empty_page_is_not(self):
        pages = DuplicatePages()
        url = f'{S}/news/1'
        pages.add(url, text('news'))
        self.assertEqual(pages.add(f'{url}?a=1', text('news') + '\ncontact info'), url)
        self.assertIsNone(pages.add(f'{url}?a=2', 'menu 1'))
        self.assertIsNone(pages.add(f'{url}?a=3', ''))


if __name__ == '__main__':
    unittest.main()
