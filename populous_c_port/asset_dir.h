/* Asset export search order (TODO P0), shared by the launcher and the PRG:
 *   1. POPULOUS_ASSET_DIR, taken as given; an explicit invalid setting never
 *      falls back (POPULOUS_DATA_DIR still overrides only <assets>/raw).
 *   2. Next to the executable (SDL_GetBasePath: /proc/self/exe on Linux,
 *      native calls on macOS/Windows): <exe>, <exe>/populous-extracted,
 *      <exe>/../binaries/populous-extracted (checkout), <exe>/../share/populous.
 *   3. Relative to the working directory: ., populous-extracted,
 *      binaries/populous-extracted, ../binaries/populous-extracted.
 *   4. The compiled POPULOUS_DEFAULT_ASSET_DIR, even if it does not exist,
 *      so loaders report their usual diagnostic for it.
 * A candidate counts only if raw/level.dat and pixels/load.pic.indices.u8 open. */
#ifndef POPULOUS_ASSET_DIR_H
#define POPULOUS_ASSET_DIR_H

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <SDL.h>

#ifndef POPULOUS_DEFAULT_ASSET_DIR
#define POPULOUS_DEFAULT_ASSET_DIR "binaries/populous-extracted"
#endif

static int asset_dir_file_opens(const char *directory, const char *name)
{
    char path[4160];
    int length = snprintf(path, sizeof path, "%s/%s", directory, name);
    if (length < 0 || (size_t)length >= sizeof path) return 0;
    FILE *file = fopen(path, "rb");
    if (file) fclose(file);
    return file != NULL;
}

static int asset_dir_is_export(const char *directory)
{
    return asset_dir_file_opens(directory, "raw/level.dat") &&
           asset_dir_file_opens(directory, "pixels/load.pic.indices.u8");
}

/* Steps 2-4 for an explicit executable directory (NULL skips step 2);
 * returns `out`, or the fallback itself if nothing matched. */
static const char *asset_dir_search(const char *exe_directory, const char *fallback,
                                    char *out, size_t size)
{
    static const char *const beside_exe[] = {"", "/populous-extracted",
                                             "/../binaries/populous-extracted", "/../share/populous"};
    static const char *const beside_cwd[] = {".", "populous-extracted",
                                             "binaries/populous-extracted", "../binaries/populous-extracted"};
    if (exe_directory && *exe_directory) {
        size_t base = strlen(exe_directory);
        while (base > 1 && (exe_directory[base - 1] == '/' || exe_directory[base - 1] == '\\')) --base;
        for (size_t i = 0; i < sizeof beside_exe / sizeof beside_exe[0]; ++i) {
            int length = snprintf(out, size, "%.*s%s", (int)base, exe_directory, beside_exe[i]);
            if (length >= 0 && (size_t)length < size && asset_dir_is_export(out)) return out;
        }
    }
    for (size_t i = 0; i < sizeof beside_cwd / sizeof beside_cwd[0]; ++i) {
        int length = snprintf(out, size, "%s", beside_cwd[i]);
        if (length >= 0 && (size_t)length < size && asset_dir_is_export(out)) return out;
    }
    return fallback;
}

/* Step 1, then the search from this executable's directory, done once per
 * process (loaders call this on every reset and sound load). */
static const char *asset_dir_resolve(void)
{
    static char resolved[4096];
    static const char *found;
    const char *directory = getenv("POPULOUS_ASSET_DIR");
    if (directory) return directory;
    if (!found) {
        char *base = SDL_GetBasePath();
        found = asset_dir_search(base, POPULOUS_DEFAULT_ASSET_DIR, resolved, sizeof resolved);
        SDL_free(base);
    }
    return found;
}

#endif
