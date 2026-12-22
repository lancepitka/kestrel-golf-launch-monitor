# Host tests of the firmware's portable code. Needs a C compiler and python3:
#   make -C firmware/tests
APP := ../Kestrel-controller/App
VECTORS := ../../protocol/vectors/controller-v3.json
BUILD := build
CC ?= cc
CFLAGS := -std=c11 -O1 -g -Wall -Wextra -Wconversion -Wshadow -Werror -I$(APP) -I$(BUILD) \
          -fsanitize=address,undefined -fno-sanitize-recover=all

.PHONY: test clean
test: $(BUILD)/test_firmware
	./$(BUILD)/test_firmware

$(BUILD)/vectors.inc: gen_vectors.py $(VECTORS)
	mkdir -p $(BUILD)
	python3 gen_vectors.py $(VECTORS) $@

$(BUILD)/test_firmware: test_firmware.c $(BUILD)/vectors.inc $(APP)/kestrel_proto.c $(APP)/kestrel_board.c $(APP)/kestrel_proto.h $(APP)/kestrel_board.h
	$(CC) $(CFLAGS) -o $@ test_firmware.c $(APP)/kestrel_proto.c $(APP)/kestrel_board.c

clean:
	rm -rf $(BUILD)
