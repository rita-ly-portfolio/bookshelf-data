# bookshelf-data

The book list behind the "My Bookshelf" page of <https://rita-ly-portfolio.github.io/bookshelf.html>.

Twice an hour `update.py` reads the shelves and puts the list online: `site/books.json` and the covers in `site/covers/`.
The page asks for it when it is opened, and again every few minutes while it is open.
If the shelves cannot be read, the last list stays and the next run tries again.
