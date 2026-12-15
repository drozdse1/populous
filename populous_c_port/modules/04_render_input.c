#include "../pop_log.h"
/*
 * modules/04_render_input.c
 * -------------------------
 * Unity-included from populous_prg.c (do not compile alone).
 * Original populous_prg.c lines 4764-5339.
 *
 * Frame draw, _move_peeps tick, Amiga/SDL shims, and input handling.
 * Prefer a4_state.h names over raw A4_WORD(0x…).
 */

/* ---- Peep framing / move_peeps ----------------------------------------- */

/* _set_frame asm:5724-5845, the whole branch chain on byte +0: zero word
 * -> 0; exact 2; bit4 (93..96); bit3 (battle base from the +6 partner);
 * exact 1 (town, no completion); bit2 (85..87, completion keeps the word);
 * mask 0x60 (101..102). Frame words are signed with 16-bit wrap. */
static int core_frame_walker(int person)
{
    if (!peep_population(person)) return 0;
    int flags = peep_flags(person), previous = peep_frame(person);
    int frame = (int16_t)(previous+1);
    if (flags == 2) {
        set_peep_frame(person,previous >= 7 ? 0 : previous+1);
        return previous >= 7;
    }
    if (flags&0x10) {
        int complete = frame > 0x60 || frame < 0x5d;
        set_peep_frame(person,complete ? 0x5d : frame);
        return complete;
    }
    if (flags&8) {
        /* asm:5759-5809 reads the +6 slot unchecked; host stops at the
         * slot table (a legal +6 always names a live partner). */
        unsigned partner = (uint16_t)peep_word(person,6);
        if (partner >= 208) return 0;
        uint32_t heading, partner_heading;
        memcpy(&heading,peeps+person*22+14,sizeof heading);
        memcpy(&partner_heading,peeps+partner*22+14,sizeof partner_heading);
        int base = heading && partner_heading ? 0x8a : !heading && !partner_heading ? 0x46 :
            peeps[(heading ? (unsigned)person : partner)*22+1] == 0 ? 0x82 : 0x86;
        int complete = frame >= base+3 || frame < base;
        set_peep_frame(person,complete ? base : frame);
        return complete;
    }
    if (flags == 1) {
        core_frame_town(person,core_check_life(peep_owner(person),peep_position(person)));
        return 0;
    }
    if (flags&4) {
        set_peep_frame(person,frame);
        return frame >= 88 || frame < 85;
    }
    if (flags&0x60) {
        int complete = frame > 0x66 || frame < 0x65;
        set_peep_frame(person,complete ? 0x65 : frame);
        return complete;
    }
    return 0;
}
/* _move_peeps asm:4058-4067,4145-4184: an exact-2 walker still alive after
 * framing (and any move) marks the peep map_who names at its own cell. No
 * owner, liveness or no_peeps test. With the port's immediate destination
 * occupancy a successful move names the walker itself, so this fires only
 * when it stays on a cell represented by another peep. */
static void core_collision_wait(int person)
{
    if (peep_population(person) <= 0) return;
    int other = core_who(peep_position(person))-1;
    if (other == person || other == -1 || peep_frame(other) || other >= 208 ||
        (peep_flags(other)&0x10)) return;
    peep_flags(other) |= 0x20;
    set_peep_frame(other,101); set_peep_word(other,6,0);
}
/* LAB_4117A (asm:4186-4210) and asm:4221-4245: a walker plots while
 * _toggle is set, (side==0)*7+8. */
static void core_plot_walker(int person)
{
    int side = peeps[person*22+1];
    if (toggle && core_plot_side(side)) core_a_putpixel(peep_position(person), (int16_t)((side == 0) * 7 + 8));
}
static void _move_peeps(void)
{
    /* asm:3254-3270: the computer player acts on last pass's pointers while
     * its latch is clear; the latch is re-read between the two calls. */
    for (int owner = 0; owner < 2; ++owner) {
        if (!stats_build_latch(owner)) core_set_devil_magnet(owner);
        if (!stats_build_latch(owner)) core_devil_effect(owner);
    }
    /* asm:3271-3335: per-pass AI bookkeeping, including the good_pop reset. */
    for (int owner = 0; owner < 2; ++owner) {
        core_town_strength[owner] = (int16_t)(stats_city_count(owner)*3 + stats_town_tally(owner));
        core_town_age(owner) = 0;
        core_good_pop(owner) = 0;
        if (toggle) core_mana_long(owner) += 1u;   /* asm:3302-3310 */
        core_city_count[owner] = 0; core_youngest_town_age[owner] = 0x4e1f;
        stats_best_town_ref(owner) = stats_oldest_town_ref(owner) = stats_youngest_town_ref(owner) = 0;
        core_oldest_town_age[owner] = 0; core_best_town_capacity[owner] = 0;
    }
    /* asm:3357-3424: release heading-bearing leaders before war recenters.
     * Presence, not liveness or reference validity, controls this prepass. */
    if (no_peeps >= 0 && no_peeps <= 208) for (int owner=0;owner<2;++owner) {
        int leader = core_leader(owner)-1;
        if (leader < 0 || leader >= no_peeps || leader >= 208) continue;
        if (peep_reference(leader) == -1) continue;
        int position = peep_position(leader);
        if (!pause && position >= 0 && position <= CORE_CELL_OFF) {
            core_target(owner) = position;
            owner_magnet(owner) = position;
        }
        core_leader(owner) = 0;
    }
    /* asm:3425-3432: consume war state even with no living residents. */
    if (war_flag) {
        core_target(0) = core_target(1) = 0x820;
        god_magnet = devil_magnet = 0x820;
    }
    /* asm:3434-3454: sounds flagged by the last _move_sprite pass. */
    if (sound_effect & 8) effect = (int16_t)(toggle + 0x43);
    if (sound_effect & 0x80) { if (!last_fire) effect = 0x46; last_fire = 3; }
    else if (last_fire) --last_fire;
    /* Existing walker/town/battle/remnant consumption; the AI ran above (asm:3255-3270). */
    for (int person = 0; person < no_peeps; ++person) {
        if (peep_population(person) <= 0) continue;
        /* asm:3459-3474: sum the pre-movement word (EXT.L) by owner byte. */
        core_good_pop(peeps[person*22+1]) += (uint32_t)(int32_t)peep_population(person);
        int flags = peep_flags(person);
        int position = peep_position(person);
        /* Entry flag, before water mutation or land recovery (asm:3481-3543):
         * any bit-4 value, with no bit-3 test. */
        if ((flags&16) && !(game_mode&GAME_MODE_WATER_FATAL))
            core_queue_terrain_raise(peep_owner(person),position);
        if (flags&16) {
            /* asm:3482-3560: any bit-4 value. Fatal removal sees the
             * original flags; otherwise lose 2*walk_death. Still wet: only
             * the signed death check. Dry: clear bit 4 alone, _set_frame
             * (completion ignored) and keep dispatching on the new byte. */
            if (game_mode&GAME_MODE_WATER_FATAL) { core_remove(person); continue; }
            uint16_t loss = (uint16_t)(2u*(uint16_t)a4_walk_death);
            set_peep_population(person,(uint16_t)((uint16_t)peep_population(person)-loss));
            if (!map_blk[position]) {
                if (peep_population(person)<=0) core_remove(person);
                continue;
            }
            peep_flags(person) = flags &= 0xef;
            core_frame_walker(person);
        } else if (!map_blk[position]) {
            /* asm:3562-3580: any non-bit-4 value, battle 8/9/0x0A/0x0D/0x0E
             * included: a town (bit 0) is removed, then the whole byte is
             * overwritten with 0x12. +6 and the partner are left alone; a
             * partner still exactly 8 keeps fighting it (core_battle), and
             * one at 9/0x0A/0x0D/0x0E only reaches the bit-3 death check. */
            if (flags&1) core_set_town(person,1);
            peep_flags(person) = 18;
            /* New water entry only reframes; exact 18 then reaches the
             * common positive-population check without other work. */
            if (peep_frame(person) >= 8) set_peep_frame(person,0);
            continue;
        }
        /* asm:3584-3599: any bit-2 value. Completion clears only 0x04 and
         * reframes through the full _set_frame chain; always death check. */
        if (flags&4) {
            if (core_frame_walker(person)) {
                peep_flags(person) &= 0xfb;
                core_frame_walker(person);
            }
            if (peep_population(person)<=0) core_remove(person);
            continue;
        }
        if (flags == 1) core_settle_tick(person);
        else if (flags == 2) {
            /* asm:4040-4046: exact 2 with a nonpositive word (a dry-out
             * loss) goes straight to the death check. */
            if (peep_population(person)<=0) { core_remove(person); continue; }
            if (!core_frame_walker(person)) { core_collision_wait(person); core_plot_walker(person); continue; }
            int position = peep_position(person);
            /* asm:4061-4081: ordinary frame completion, before move/loss.
             * Water cells never get here: they end the turn at the top. */
            if (map_blk[position] == 53) {
                core_remove(person);
                effect = 66;
                if (!(game_mode&2)) map_blk[position] = 15;
                continue;
            }
            /* asm:4092-4122: first walker of the pass for the enemy's AI
             * (host slot+1 encoding), then terrain flattening. */
            int owner = peep_owner(person);
            if (!stats_oldest_town_ref(owner ? 0 : 1)) stats_oldest_town_ref(owner ? 0 : 1) = (uint32_t)(person+1);
            if (!stats_build_latch(owner)) core_one_block_flat(position,owner);
            core_move(person);
            /* asm:4100-4117: drop a stale +0x12 cell, then this path's loss. */
            if (peep_word(person,18) &&
                (int16_t)(peep_position(person)-peep_heading(person)) != peep_word(person,18))
                set_peep_word(person,18,0);
            set_peep_population(person,peep_population(person)-a4_walk_death);
            core_collision_wait(person);
            if (peep_population(person)>0) core_plot_walker(person);   /* asm:4140-4144 */
            if (peep_population(person)<=0) core_remove(person);
        } else if (flags&0x60) {
            /* _move_peeps asm:4213-4268, tested before bit 3: loss every
             * tick, unsigned old counter. */
            core_frame_walker(person);
            core_plot_walker(person);   /* asm:4220-4245, before the loss */
            set_peep_population(person,peep_population(person)-a4_walk_death);
            unsigned previous = (uint16_t)peep_word(person,6);
            set_peep_word(person,6,(uint16_t)(previous+1));
            if (previous > 14) {
                peep_flags(person) &= 0x9f;
                core_frame_walker(person);
                if (peep_flags(person) == 2) core_move(person);
            }
            /* A retry can create a reciprocal battle before attrition kills us. */
            if (peep_population(person)<=0) core_remove(person);
        } else if (flags&8) {
            /* asm:4269-4282: only an exact-8 peep runs _do_battle itself.
             * _set_battle (asm:6568-6600) makes the attacker 8 and the defender
             * (flags&7)|8 (walker 0x0A, town 9), so a pair fights once per
             * pass, at the attacker's visit whatever its slot; other bit-3
             * states only reach the death check. _do_battle has no partner
             * population or index-order test (asm:6066-6084).
             * _set_battle only links two live slots below no_peeps, which
             * never shrinks in play, so the bounds only reject a corrupt +6
             * (outside the slot table, or self) that the source would chase. */
            int other = (uint16_t)peep_word(person,6);
            if (flags == 8) {
                /* _do_battle asm:6074-6082: toggle*7+8, no side filter. */
                core_a_putpixel(peep_position(person), (int16_t)(toggle*7+8));
                if (other < no_peeps && other != person) core_battle(person,other);
            } else if (peep_population(person)<=0) core_remove(person);
        } else if (flags&0x80) {
            /* asm:4283-4315: any bit-7 value (ordinary remnant 0x80). */
            if (!core_who(position)) core_set_who(position,person+1);
            unsigned previous = (uint16_t)peep_word(person,6);
            set_peep_word(person,6,(uint16_t)(previous-1u));
            if (!previous || peep_population(person)<=0) core_remove(person);
        } else if (peep_population(person)<=0) core_remove(person);
    }
    /* asm:4349-4370: publish this pass's town and city counts. */
    for (int owner = 0; owner < 2; ++owner) {
        stats_town_tally(owner) = core_town_age(owner);
        stats_city_count(owner) = core_city_count[owner];
    }
}
static void _show_the_shield(void) { core_shield_state(); }
static void _sculpt(void) {}
static void _zoom_map(int16_t d) {}
/* _set_temp_view asm:3151-3160; restored by the countdown in game_tick. */
static void core_set_temp_view(int16_t who)
{
    if (!view_timer) old_view_who = view_who;
    view_timer = 10;
    view_who = who;
}
/* _interogate asm:2719-2765: first sprite entry with mx in [x,x+12] and
 * my in [y,y+8]; query mode only. right = _right_button nonzero (up, the
 * left press) keeps the view; a right press (0) is temporary. */
static void core_interogate(int mx, int my, int right)
{
    for (int i = 0; i < no_sprites && i < 64; ++i) {
        int16_t x = sprite_x(i), y = sprite_y(i), who = sprite_who(i);
        if (mx < x || mx > x+12 || my < y || my > y+8) continue;
        if (core_tool == 2) {
            if (right) { view_timer = 0; view_who = who; }
            else core_set_temp_view(who);
        }
        return;
    }
}
static void _interogate(void) { core_interogate(mousex,mousey,right_button); }
/* xoff/yoff = cell column/row - 3; ASR.W #6 floors negative rows. */
static void core_view_cell(int16_t cell)
{
    xoff = (int16_t)((cell & 63) - 3);
    yoff = (int16_t)((cell >= 0 ? cell/64 : -((-cell+63)/64)) - 3);
}
/* Battle cycle, asm:2229-2290. The original never stops when no battle exists
 * and view_fight+1 == no_peeps (the wrap skips the end test); bound the scan. */
static void core_next_battle(void)
{
    if (!no_peeps) return;
    if (view_fight >= no_peeps) view_fight = 0;
    int start = view_fight + 1, person = start;
    for (int seen = 0; seen <= no_peeps; ++seen, ++person) {
        if (person >= no_peeps) person = 0;
        if (person == start && seen) return;
        if ((peep_flags(person) & 0x08) && peep_population(person)) {
            core_view_cell(peep_position(person));
            view_fight = (int16_t)person;
            core_set_temp_view((int16_t)(person+1));
            return;
        }
    }
}
/* Own-walker cycle, asm:2291-2395: left picks peeps with a heading reference,
 * right picks ordinary walkers (type 1); both need positive population. */
static void core_next_person(int left)
{
    if (!no_peeps) return;
    if (view_people >= no_peeps) view_people = 0;
    int start = view_people + 1, person = start;
    for (int seen = 0; ; ++person) {
        if (person == start && seen) return;
        if (person == no_peeps) person = 0;
        seen = 1;
        if (peep_owner(person) != player || peep_population(person) <= 0) continue;
        uint32_t reference; memcpy(&reference,peeps+person*22+14,sizeof reference);
        if (left ? reference != 0 : peep_flags(person) == 1) {
            core_view_cell(peep_position(person));
            view_people = (int16_t)person;
            core_set_temp_view((int16_t)(person+1));
            return;
        }
    }
}
/* Toolbar clicks of _zoom_map, asm:1700-2451 (power grid jump table asm:2406-2424).
 * left is the original argument (left button held). Mailbox posts happen only
 * when post is set; costs, permissions, war and pause stay with the consumer
 * and the power routines. Swamp alone checks mana > cost and permission bit 4
 * before arming the map target. Camera, tool and audio-flag icons always act.
 * Returns whether (sx,sy) hits a handled icon. */
static int core_toolbar(int sx, int sy, int left, int post)
{
    int iso_c = sx/2 + sy - 32, iso_r = sy - sx/2 + 32;
    if (sy >= 200) return 0;
    int owner_ok = player >= 0 && player <= 1;
    uint8_t *mailbox = owner_ok ? stats_bytes(player) : NULL;
    post = post && owner_ok;
    if (iso_c > 0x112) {
        /* System icons asm:1700-1829: options, game options, pause, sound. */
        int icon = (iso_c-0x110)/16, line = (iso_r-0x20)/16;
        /* d_screen flashes asm:1717-1727,1783-1793,1810-1818; sound icons
         * toggle _back_scr instead (asm:1733-1781), pause none. */
        if ((icon == 0 && line == 0) || (icon == 1 && line == 1) || (icon == 2 && line == 2)) core_flash_icon(0x17e4,icon,line);
        if (icon == 0 && line == 0) { if (post) { mailbox[0] = 14; mailbox[1] = (uint8_t)left; mailbox[2] = 7; } }
        /* asm:1744-1781: switching on also stops all four channels. */
        else if (icon == 0 && line == 3) { if ((music_off = !music_off)) core_kill_effect(0,4); }
        else if (icon == 0 && line == 4) { if ((effect_off = !effect_off)) core_kill_effect(0,4); }
        else if (icon == 1 && line == 1) { if (post) { mailbox[0] = 14; mailbox[2] = 8; } }
        /* asm:1799-1805: post {14,-,6} (byte 1 untouched); the next mailbox
         * read toggles via _do_action y=6 (asm:18591-18608), also paused. */
        else if (icon == 1 && line == 3) { if (post) { mailbox[0] = 14; mailbox[2] = 6; } }
        else if (icon == 2 && line == 2) { if (post) { mailbox[0] = 14; mailbox[2] = 2; } }
        else return 0;
        return 1;
    }
    if (iso_r < 0x92) return 0;
    int icon = (iso_c-0x60)/16, line = (iso_r-0x90)/16;
    if (icon < 0 || icon > 8) return 0;
    if (icon >= 3 && icon <= 5 && line <= 2) {
        /* Scroll pad asm:1838-1902; its centre recentres on view_who. All
         * nine cells flash first (asm:1842-1851). */
        core_flash_icon(0x12c0,icon,line);
        if (icon == 4 && line == 1) {
            if (view_who > 0 && view_who <= no_peeps) core_view_cell(peep_position(view_who-1));
        } else {
            xoff = (int16_t)(xoff + (icon == 5) - (icon == 3));
            yoff = (int16_t)(yoff + (line == 2) - (line == 0));
        }
    } else if (icon <= 2) {
        if (line > 2) return 0;
        /* Flashes asm:1930-1940,1952-1975,1984-2017: all but icon 0 lines
         * 1,2 and the papal icon under _paint_map; swamp flashes even unarmed. */
        if (!(icon == 0 && line) && !(icon == 1 && line == 2) && !(icon == 1 && line == 0 && paint_map)) core_flash_icon(0x12c0,icon,line);
        if (!post) return 1;
        if (icon == 0 && line == 0) { mailbox[0] = 14; mailbox[2] = 4; }
        else if (icon == 1 && line == 0) { if (!paint_map) { mailbox[0] = 14; mailbox[2] = 3; } }
        else if (icon == 1 && line == 1) { mailbox[0] = 6; mailbox[1] = (uint8_t)xoff; mailbox[2] = (uint8_t)yoff; }
        else if (icon == 2 && line == 0) { mailbox[0] = 3; mailbox[1] = (uint8_t)xoff; mailbox[2] = (uint8_t)yoff; }
        else if (icon == 2 && line == 1) { mailbox[0] = 14; mailbox[2] = 5; }
        else if (icon == 2 && line == 2) {
            if ((core_mana(player) > (int32_t)mana_swamp_cost && (stats_power_mask(player)&0x10)) || paint_map)
                /* asm:2036-2039: _mode = (_mode & 3) | 8 drops the magnet bit. */
                { if (core_tool == 1) core_tool = core_magnet_return; core_swamp_selected = 1; core_set_pointer(); }
        }
    } else if (icon <= 5) {
        /* Tendency icons asm:2043-2089: _do_action y=1 with x = tendency. */
        static const int8_t tendency[3][2] = {{0,-1},{1,3},{2,-1}};
        if (line < 3 || line > 4 || tendency[icon-3][line-3] < 0) return 0;
        if (post) { mailbox[0] = 14; mailbox[1] = (uint8_t)tendency[icon-3][line-3]; mailbox[2] = 1; }
    } else if (icon == 6) {
        /* Mode icons asm:2090-2133: 0 query, 1 terrain, 2 papal magnet; each
         * clears the swamp bit. core_tool: 0 terrain, 1 magnet, 2 query. */
        if (line > 2) return 0;
        /* asm:2117-2128: the magnet sets bit 2 over _mode & 3. */
        if (line == 2 && core_tool != 1) core_magnet_return = core_tool;
        core_tool = line == 0 ? 2 : line == 2; core_swamp_selected = 0; core_set_pointer();
    } else if (icon == 7) {
        /* asm:2134-2228: left views the leader (else the magnet), right the magnet. */
        if (line <= 1) core_flash_icon(0x12c0,icon,line);   /* asm:2134-2142,2226-2235 */
        if (line == 0) {
            if (!owner_ok) return 1;
            int16_t leader = core_leader(player);
            if (left && leader > 0 && leader <= no_peeps) {
                core_view_cell(peep_position(leader-1));
                core_set_temp_view(leader);
            } else if (left || core_target(player)) core_view_cell(core_target(player));
        } else if (line == 1) core_next_battle();
        else return 0;
    } else {
        if (line != 0) return 0;
        core_flash_icon(0x12c0,icon,line);   /* asm:2296-2305 */
        core_next_person(left);
    }
    /* Common tail asm:2425-2440. */
    if (xoff < 0) xoff = 0;
    if (xoff > 56) xoff = 56;
    if (yoff < 0) yoff = 0;
    if (yoff > 56) yoff = 56;
    return 1;
}
static void _do_place_funny(int16_t a) { core_place_funny(a,0); }

/* ___ shims (SDL / stdlib backed) */
static void *amiga_alloc_mem(uint32_t s,uint32_t a){(void)a;return calloc(1,s);}
static void amiga_free_mem(void *p){free(p);}
static void ___open_screen(void)
{
    ensure_prg_screen();
    POP_LOGD("SDL", "open_screen (real window created)");
}
static void ___read_sprites(int16_t n){POP_LOGD("PRG", "read_sprites %d",n);}
static void ___sprite_to_amiga(void){POP_LOGD("PRG", "sprite_to_amiga");}
static void ___start_game(void){POP_LOGD("PRG", "start_game"); core_sound_start();}
static void ___set_serial(void){POP_LOGD("PRG", "set_serial");}
static void ___load_ground(int16_t a, int16_t terrain)
{
    /* Rule tables and indexed graphics are loaded transactionally by game_reset. */
    (void)a; (void)terrain;
}
static void ___Setscreen(int16_t m,void *s1,void *s2){POP_LOGD("SDL", "Setscreen");}
static void ___copy_screen(void *d,void *s){POP_LOGD("SDL", "copy_screen");}
static void ___toggle_icon(int16_t i,int16_t a,int16_t b,void *scr){POP_LOGD("SDL", "toggle_icon 0x%04x",(uint16_t)i);}
static void ___draw_it(int16_t y,int16_t x){_draw_it(y, x);}
static void ___draw_s_32(int16_t x,int16_t y,void *scr){POP_LOGD("SDL", "draw_s_32");}
static void ___draw_sprite(int16_t f,int16_t x,int16_t y,void *scr){POP_LOGD("SDL", "draw_sprite");}
static void ___clr_wsc(void)
{
    /* Called every frame before main draw in the _animate path.
     * For the demo, we can use it to occasionally "age" or reset minor overlay state
     * (e.g. help the shield timer or dim a temp effect). Keeps the transcribed loop active.
     */
    if (demo_shield_timer > 0 && (growth_tick & 1)) {
        demo_shield_timer--;  /* gentle decay if not refreshed */
    }
    /* printf removed for clean demo runs */
}
static void ___swap_screens(void)
{
    ensure_prg_screen();
    if (prg_screen) amiga_present(prg_screen);
}
static int  ___show_world(void){POP_LOGD("PRG", "show_world");return 0;}
static void ___return_to_game(void){POP_LOGD("PRG", "return_to_game");}
static void ___display_debug(void){POP_LOGD("PRG", "display_debug (1993)");}
static void ___paint_the_map(void *p){POP_LOGD("PRG", "paint_the_map");}
static void ___text(const char *s,int16_t y,int16_t x,void *scr){POP_LOGD("SDL", "text %s",s?s:"");}
static void ___a_putpixel(int16_t c,int16_t pos){POP_LOGD("SDL", "a_putpixel");}
static void ___keyboard(void)
{
    SDL_Event event;
    while (!prg_quit && SDL_PollEvent(&event)) game_handle_event(&event);
}

/* ---- Input / SDL events --------------------------------------------- */

static void game_handle_event(const SDL_Event *event)
{
    if (event->type == SDL_QUIT) { prg_quit = 1; return; }
    if (event->type == SDL_KEYDOWN) {
        SDL_Keycode key = event->key.keysym.sym;
        /* _read_serial's abort: Shift+Esc while waiting for the other side. */
        if (key == SDLK_ESCAPE && (event->key.keysym.mod & KMOD_SHIFT) && core_serial_blocked()) { core_serial_cancel = 1; return; }
        if (key == SDLK_ESCAPE) { prg_quit = 1; return; }
        if (core_disk_message) return;   /* _do_message reads only the mouse */
        /* _show_world's _get_name reads ___keyboard (_asckey). */
        if (core_req.kind == CORE_REQ_WORLD) {
            if (key == SDLK_RETURN || key == SDLK_KP_ENTER) core_world_key(13);
            else if (key >= 0 && key < 0x80) core_world_key((int)key);
            return;
        }
        if (core_req.kind == CORE_REQ_FILE) {   /* _save_load's _get_name */
            if (key == SDLK_RETURN || key == SDLK_KP_ENTER) core_file_key(13);
            else if (key >= 0 && key < 0x80) core_file_key((int)key);
            return;
        }
        /* _get_a_message's _get_name; the received message closes on Return. */
        if (core_req.kind == CORE_REQ_MSG_OUT || core_req.kind == CORE_REQ_MSG_IN) {
            if (key == SDLK_RETURN || key == SDLK_KP_ENTER) core_msg_key(13);
            else if (key >= 0 && key < 0x80) core_msg_key((int)key);
            return;
        }
        /* _two_players' _get_name on SEND LOGIN / BAUD RATE. */
        if (core_req.kind == CORE_REQ_TWO) {
            if (key == SDLK_RETURN || key == SDLK_KP_ENTER) core_two_key(13);
            else if (key >= 0 && key < 0x80) core_two_key((int)key);
            return;
        }
        if (core_req.kind || core_lord.shown) return;   /* the requester and lord loops read only the mouse */
        /* _end_game waits for the requester (asm:14370-14385): any other key. */
        if (core_end_shown && core_result) { if (!event->key.repeat) core_leave_end(); return; }
        if (!event->key.repeat) {
            /* _animate asm:917: unhandled keys go to _paint_the_map, which
             * acts only with _paint_map set (Amiga raw codes). */
            int raw = key >= SDLK_F1 && key <= SDLK_F8 ? 0x50 + (int)(key - SDLK_F1) :
                      key == SDLK_DELETE ? 0x46 : key >= SDLK_1 && key <= SDLK_9 ? (int)(key - SDLK_0) : -1;
            if (raw >= 0 && core_paint_the_map(raw, (event->key.keysym.mod & KMOD_SHIFT) != 0)) return;
            if (core_serial_live() && core_serial_shortcut(key)) return;
            if (key == SDLK_SPACE) pause = !pause;
            if (key == SDLK_d) { diagnostic_view = !diagnostic_view; xoff = yoff = diagnostic_view ? 0 : 6; }
            if (key == SDLK_r && !game_reset_start(current_start))
            POP_LOG_ERROR("Reset failed; keeping the current game.");
            /* Port keys 0-3 post like the tendency icons (asm:2043-2089). */
            if (key >= SDLK_0 && key <= SDLK_3 && player >= 0 && player <= 1 &&
                (!core_serial_live() ? !core_result : !core_result && core_serial_can_post())) {
                uint8_t *mailbox = stats_bytes(player);
                mailbox[0] = 14; mailbox[1] = (uint8_t)(key-SDLK_0); mailbox[2] = 1;
            }
            if (key == SDLK_m) { if (core_tool != 1) { core_magnet_return = core_tool; core_tool = 1; } else core_tool = core_magnet_return; core_set_pointer(); }
            if (key == SDLK_q) _do_quake();
            if (key == SDLK_f) _do_flood();
            if (key == SDLK_v) _do_volcano();
            if (key == SDLK_k) _do_knight();
            /* Host binding, not original A (which was a debug win). */
            if (key == SDLK_a) _do_war();
            /* Host S mapping for source selection asm:2021-2042 (> cost). */
            if (key == SDLK_s && player >= 0 && player <= 1 &&
                ((core_mana(player) > (int32_t)mana_swamp_cost &&
                  (stats_power_mask(player)&0x10)) || paint_map)) {
                if (core_tool == 1) core_tool = core_magnet_return;   /* as the icon, asm:2036-2039 */
                core_swamp_selected = 1; core_set_pointer();
            }
        }
        if ((key == SDLK_LEFT || key == SDLK_KP_4 || key == SDLK_KP_7 || key == SDLK_KP_1) && xoff > 0) --xoff;
        if ((key == SDLK_RIGHT || key == SDLK_KP_6 || key == SDLK_KP_9 || key == SDLK_KP_3) && xoff < 56) ++xoff;
        if ((key == SDLK_UP || key == SDLK_KP_8 || key == SDLK_KP_7 || key == SDLK_KP_9) && yoff > 0) --yoff;
        if ((key == SDLK_DOWN || key == SDLK_KP_2 || key == SDLK_KP_1 || key == SDLK_KP_3) && yoff < 56) ++yoff;

    }
    if (event->type == SDL_MOUSEMOTION && prg_screen) {
        int width, height;
        SDL_GetWindowSize(prg_screen->window, &width, &height);
        if (width > 0 && height > 0) {
            int x = event->motion.x, y = event->motion.y;
            if (x < 0) x = 0;
            if (x >= width) x = width - 1;
            if (y < 0) y = 0;
            if (y >= height) y = height - 1;
            mousex = (int16_t)((int64_t)x * prg_screen->width / width);
            mousey = (int16_t)((int64_t)y * prg_screen->height / height);
            big_mousex = mousex;
            big_mousey = mousey;
            /* _sculpt asm:7406-7416 keeps _cur_x/_cur_y on the vertex under
             * the pointer; _paint_the_map posts there. */
            int column, row;
            /* asm:7307-7314: in the plain raise/lower mode a frame without
             * sprites returns before the cursor is stored. */
            if (!diagnostic_view && !core_req.kind && (core_tool || core_swamp_selected || core_sculpt_visible()) &&
                game_pick(mousex,mousey,&column,&row)) {
                cur_x = (int16_t)column; cur_y = (int16_t)row;
            }
            /* continue_3EC20 asm:969-975 interrogates only while a button
             * is down (active-low 0); hovering selects nothing. */
        }
    }
    if (event->type == SDL_MOUSEBUTTONDOWN && prg_screen) {
        int width,height; SDL_GetWindowSize(prg_screen->window,&width,&height);
        if (width <= 0 || height <= 0 || event->button.x < 0 || event->button.y < 0 ||
            event->button.x >= width || event->button.y >= height) return;
        int sx = (int64_t)event->button.x*320/width, sy = (int64_t)event->button.y*256/height;
        /* Requesters take the left press at the pointer (_left_button,
         * _mousex/_mousey); _end_game continues only on its button. */
        if (core_req.kind || core_disk_message || core_lord.shown || (core_end_shown && core_result)) {
            if (event->button.button != SDL_BUTTON_LEFT) return;
            mousex = (int16_t)sx; mousey = (int16_t)sy;
            if (core_lord.shown) core_lord_leave();   /* _left_button cleared, asm:14503 loop */
            else if (core_disk_message) core_disk_click();
            else if (core_req.kind) core_requester_click();
            else { core_end_button_layout(0); if (core_check_cancel(core_end_button,NULL)) core_leave_end(); }
            return;
        }
        /* _zoom_map minimap asm:1658-1697: (mousex>>1)+mousey-32 and
         * mousey-(mousex>>1)+32 inside 0..63, minus 3, clamped to 0..56;
         * either button (_animate asm:976-989). */
        int column = (sx>>1) + sy - 32, row = sy - (sx>>1) + 32;
        if (!diagnostic_view && column>=0 && column<64 && row>=0 && row<64) {
            if (event->button.button == SDL_BUTTON_LEFT || event->button.button == SDL_BUTTON_RIGHT) {
                column -= 3; row -= 3;
                xoff = (int16_t)(column < 0 ? 0 : column > 56 ? 56 : column);
                yoff = (int16_t)(row < 0 ? 0 : row > 56 ? 56 : row);
            }
            return;
        }
        /* A finished game never consumes mailboxes; drop the post. Paused,
         * _animate still reads them every frame (asm:676-682,1010-1012).
         * _zoom_map runs only for the left or right button (asm:976-989). */
        if (!diagnostic_view && (event->button.button == SDL_BUTTON_LEFT ||
            event->button.button == SDL_BUTTON_RIGHT) &&
            core_toolbar(sx,sy,event->button.button == SDL_BUTTON_LEFT,
                         !core_serial_live() ? !core_result : !core_result && core_serial_can_post())) return;
        /* Query mode skips _sculpt: clicks only interrogate (asm:963-975). */
        if (core_tool == 2 && !core_swamp_selected) {
            if (!diagnostic_view && (event->button.button == SDL_BUTTON_LEFT ||
                event->button.button == SDL_BUTTON_RIGHT))
                core_interogate(sx,sy,event->button.button == SDL_BUTTON_LEFT);   /* right up: kept, asm:2745-2747 */
            return;
        }
        /* _sculpt asm:7295 / _do_magnet asm:6784: keep camera usable,
         * but reject world input before consuming an armed target. */
        if (pause || core_result || war_flag) return;
        if (diagnostic_view) {
            if (sy>=240) return;
            column=(sx+xoff)/4; row=(sy+yoff)/4;
            if (column>=64 || row>=64) return;
        } else if (!game_pick(sx,sy,&column,&row)) return;
        if (core_serial_live()) {   /* two players: _sculpt/swamp/magnet go through the mailbox */
            if (event->button.button == SDL_BUTTON_LEFT || event->button.button == SDL_BUTTON_RIGHT)
                core_serial_world_click(column,row,event->button.button == SDL_BUTTON_LEFT);
            return;
        }
        /* _sculpt asm:7271-7560: raise/lower, swamp and papal magnet only
         * post into the _player mailbox; the next game tick's consumer
         * decides mana, cost and bounds (asm:17929-17995). */
        if (event->button.button == SDL_BUTTON_LEFT || event->button.button == SDL_BUTTON_RIGHT)
            core_sculpt(column,row,event->button.button == SDL_BUTTON_LEFT ? 1 : -1);
    }
    /* Unsupported special powers remain inert. */
}
static void ___setup_mouse(void){POP_LOGD("SDL", "setup_mouse");}
static void ___AddIntServer(int16_t l,void *is){POP_LOGD("PRG", "AddIntServer %d",l);}
static void ___RemIntServer(int16_t l,void *is){POP_LOGD("PRG", "RemIntServer %d",l);}
static void ___Delay(int16_t t){/*SDL_Delay*/;}
static void ___reset_screen(void *v){POP_LOGD("SDL", "reset");}
static void ___free_amiga_sprites(void){POP_LOGD("PRG", "free sprites");}
static void ___free_all_sounds(void){core_free_all_sounds();}
static void ___close_channels(void){audio_close();}
static void *___FindTask(void *t){return (void*)1;}
static void ___exit(int16_t c){POP_LOGD("PRG", "exit");exit(c);}
static int32_t ___mulu(int32_t a,int32_t b){return a*b;}
static int32_t ___divs(int32_t a,int32_t b){return b?a/b:0;}
/* Correct implementation of the game's _newrand (from the disassembly BANNER and tetracorp analysis).
 * It is a 16-bit LCG that only produces values 0..32767.
 * Uses the emulated global 'seed' variable (A4 offset 0x99e2).
 */
static uint16_t ___newrand(void)
{
    uint16_t d0 = seed;

    /* MULU #$24a1 */
    uint32_t temp = (uint32_t)d0 * 0x24a1;
    d0 = (uint16_t)temp;

    /* ADDI.W #$24df */
    d0 += 0x24df;

    /* BCLR #$F  (clear bit 15) */
    d0 &= 0x7fff;

    seed = d0;   /* write back to the global the game uses */
    return d0;
}

/* When you paste the next chunk (more of _animate, _move_peeps, _draw_map, any _do_* etc.)
 * we will replace the corresponding stub or extend the logic above with the real 68k translation,
 * keeping A4 + SDL low-level + all the 1993 notes.
 */

