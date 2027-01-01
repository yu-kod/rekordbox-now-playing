/* テスト用：rekordboxのデッキ情報と同じ形のポインタ構造だけを持つ偽物。標準入力の数字でMASTERを切り替える */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifndef DRIFT
#define DRIFT 0
#endif
char *root = (char *)1;
static char *block(void) { return calloc(1, 0x1000); }
static void put(char *at, int offset, void *value) { *(void **)(at + offset) = value; }
int main(void) {
    char *a = block(), *b = block(), *decks = block(), *master = block();
    const char *texts[] = {"Title: 作曲者あり\nArtist: 歌手\nAlbum: \n", "Title: USBだけの曲 (feat. 見本)\nArtist: だれか\nAlbum: x\n", "", ""};
    for (int i = 0; i < 4; i++) {
        char *deck = block(), *info = block(), *text = block();
        strcpy(text, texts[i]);
        put(info, 0xF0 + DRIFT, text); put(deck, 0x168 + DRIFT, info); put(decks, 0x80 + 8 * i, deck);
    }
    put(b, 0x410 + DRIFT, decks); put(b, 0x278, master); put(a, 0x20, b);
    root = a;
    for (int c; (c = getchar()) != EOF;) if (c >= '0' && c < '4') master[0x124] = c - '0';
    return 0;
}
