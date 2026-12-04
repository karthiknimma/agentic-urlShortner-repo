.PHONY: install demo test greenfield brownfield ambiguous clean
install: ; pip install -r requirements.txt
demo: ; python -m agentic_sdlc demo
test: ; pytest
greenfield: ; python -m agentic_sdlc run greenfield
brownfield: ; python -m agentic_sdlc run brownfield
ambiguous: ; python -m agentic_sdlc run ambiguous
clean: ; rm -rf runs
