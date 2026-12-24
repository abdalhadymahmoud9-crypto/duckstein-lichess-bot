import os, tarfile, urllib.request

SF = "https://github.com/official-stockfish/Stockfish/releases/download/sf_17.1/stockfish-ubuntu-x86-64-avx2.tar"

if not os.path.exists("/tmp/stockfish"):
    urllib.request.urlretrieve(SF, "/tmp/sf.tar")
    with tarfile.open("/tmp/sf.tar") as t:
        t.extractall("/tmp/sfx")
    for root, _dirs, files in os.walk("/tmp/sfx"):
        for f in files:
            if f.startswith("stockfish-ubuntu"):
                os.replace(os.path.join(root, f), "/tmp/stockfish")
                os.chmod("/tmp/stockfish", 0o755)

os.environ["ENGINE_PATH"] = "/tmp/stockfish"
exec(open("bot.py").read(), {"__name__": "__main__"})
