import unittest

from app.main import app


class RouteUniquenessTests(unittest.TestCase):
    def test_no_duplicate_http_method_path_pairs(self):
        seen = {}
        duplicates = []
        for route in app.routes:
            path = getattr(route, "path", None)
            methods = getattr(route, "methods", None) or set()
            for method in methods:
                if method in {"HEAD", "OPTIONS"}:
                    continue
                key = (method, path)
                if key in seen:
                    duplicates.append((key, seen[key], getattr(route, "name", "")))
                else:
                    seen[key] = getattr(route, "name", "")
        self.assertEqual(duplicates, [])


if __name__ == "__main__":
    unittest.main()
