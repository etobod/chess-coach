def test_package_imports():
    import chess_coach

    assert isinstance(chess_coach.__version__, str)
    assert chess_coach.__version__
