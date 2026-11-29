package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestRememberedSessionSurvivesRestartAndLogoutRevokes(t *testing.T) {
	s, e := openStore(filepath.Join(t.TempDir(), "session.sqlite3"))
	if e != nil {
		t.Fatal(e)
	}
	defer s.db.Close()
	p, e := s.register("remember_test", "test-password-895432")
	if e != nil {
		t.Fatal(e)
	}
	raw := token()
	if e = s.createSession(raw, p.ID, time.Now().Add(time.Hour)); e != nil {
		t.Fatal(e)
	}
	var stored string
	s.db.QueryRow("SELECT hash FROM sessions").Scan(&stored)
	if stored == raw || len(stored) != 64 {
		t.Fatal("session bearer stored without hashing")
	}
	w, e := newWorld(s, "../client/assets")
	if e != nil {
		t.Fatal(e)
	}
	h := newHandler(w, "")
	request := func(path, body string) int {
		r := httptest.NewRequest(http.MethodGet, path, nil)
		if body != "" {
			r = httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		}
		r.Header.Set("Authorization", "Bearer "+raw)
		out := httptest.NewRecorder()
		h.ServeHTTP(out, r)
		return out.Code
	}
	if request("/api/state", "") != 200 {
		t.Fatal("remembered session lost after restart")
	}
	if request("/api/logout", "{}") != 200 || request("/api/state", "") != 401 {
		t.Fatal("logout did not revoke session")
	}
	if _, ok := s.session(raw); ok {
		t.Fatal("revoked credential survived in database")
	}
}

func TestMatchRewardsMatchBalances(t *testing.T) {
	s, err := openStore(filepath.Join(t.TempDir(), "rewards.sqlite3"))
	if err != nil {
		t.Fatal(err)
	}
	defer s.db.Close()
	w := &World{store: s}
	winner, err := s.register("reward_winner", "test-password-895432")
	if err != nil {
		t.Fatal(err)
	}
	loser, err := s.register("reward_loser", "test-password-895432")
	if err != nil {
		t.Fatal(err)
	}
	r := &Room{
		Battle: &Battle{ID: "reward-test"},
		Members: []*Member{
			{ID: winner.ID, Seat: 0},
			{ID: loser.ID, Seat: 4},
			{ID: -9, Seat: 8, AI: 1},
		},
	}
	w.finish(r, 0, "test")
	shown := r.Battle.Result.Rewards
	if len(shown) != 2 {
		t.Fatalf("expected exactly the two human rewards, got %v", shown)
	}
	for _, tc := range []struct {
		before         *Profile
		gold, xp, wins int
	}{{winner, 3000, 60, 1}, {loser, 1500, 20, 0}} {
		before := tc.before
		if got := shown[strconv.FormatInt(before.ID, 10)]; got != tc.gold {
			t.Fatalf("player %d result gold = %d, want %d", before.ID, got, tc.gold)
		}
		if paid, err := s.reward(r.Battle.ID, before.ID, tc.wins == 1); err != nil || paid != 0 {
			t.Fatalf("duplicate payout = %d, error = %v", paid, err)
		}
		after, err := s.profile(before.ID)
		if err != nil {
			t.Fatal(err)
		}
		if after.Gold-before.Gold != tc.gold || after.XP-before.XP != tc.xp ||
			after.Wins-before.Wins != tc.wins || after.Games-before.Games != 1 {
			t.Fatalf("incorrect settlement for %s: before %+v, after %+v", before.Name, before, after)
		}
	}
}

func TestRoomMatchSettlementReturnAndSecondMatch(t *testing.T) {
	s, e := openStore(filepath.Join(t.TempDir(), "match.sqlite3"))
	if e != nil {
		t.Fatal(e)
	}
	defer s.db.Close()
	w, e := newWorld(s, "../client/assets")
	if e != nil {
		t.Fatal(e)
	}
	a, _ := s.register("match_owner", "test-password-895432")
	b, _ := s.register("match_friend", "test-password-895432")
	command := func(id int64, c Command) {
		t.Helper()
		if e := w.command(id, c); e != nil {
			t.Fatalf("%s: %v", c.Action, e)
		}
	}
	command(a.ID, Command{Action: "create", Map: 4, Capacity: 8})
	r, _ := w.roomFor(a.ID)
	command(b.ID, Command{Action: "join", Room: r.ID})
	command(a.ID, Command{Action: "settings", Map: 9})
	snapshot, _ := w.snapshot(b.ID)
	if snapshot.Room.Map != 9 {
		t.Fatal("owner map not synchronized")
	}
	bots := make([]BotChoice, 16)
	for i := range bots {
		bots[i].Seat = i
	}
	bots[8] = BotChoice{8, 3, 30}
	bots[12] = BotChoice{12, 1, 0}
	command(a.ID, Command{Action: "bots", Bots: bots})
	for match := 0; match < 2; match++ {
		command(a.ID, Command{Action: "vehicle", Vehicle: 30 - match})
		command(a.ID, Command{Action: "start"})
		battle := r.Battle
		if battle.Map != 9 || len(battle.Units) != 4 {
			t.Fatal("bad match state")
		}
		for _, u := range battle.Units {
			if u.SP != 100 {
				t.Fatal("starting SP changed")
			}
		}
		// A spectator's death must not stop AI-vs-AI turns. Human is retained in
		// the room while the authoritative match keeps progressing.
		battle.Units[0].HP = 0
		battle.Units[1].HP = 0
		battle.Active = 8
		turns := 0
		for battle.Result == nil && turns < 250 {
			battle.aiAt = time.Now().Add(-time.Second)
			w.tick()
			finishAIWalkForTest(t, w, battle)
			if battle.pending != nil {
				battle.busyUntil = time.Now().Add(-time.Second)
				w.tick()
			}
			if battle.Result == nil && battle.Active < 8 {
				t.Fatal("dead human stalled AI match")
			}
			turns++
		}
		if battle.Result == nil {
			t.Fatal("AI match never finished")
		}
		data, _ := json.Marshal(battle)
		if len(data) > 4*1024*1024 {
			t.Fatal("unbounded snapshot")
		}
		before, _ := s.profile(a.ID)
		w.finish(r, -1, "duplicate")
		after, _ := s.profile(a.ID)
		if before.Gold != after.Gold || before.Games != match+1 {
			t.Fatal("settlement duplicated")
		}
		command(a.ID, Command{Action: "return"})
		snapshot, _ = w.snapshot(a.ID)
		if snapshot.Room.Battle != nil {
			t.Fatal("returned player remained trapped in result")
		}
		if e := w.command(a.ID, Command{Action: "start"}); e == nil {
			t.Fatal("started before friend returned")
		}
		command(b.ID, Command{Action: "return"})
		if r.Battle != nil {
			t.Fatal("match state leaked into room")
		}
	}
}
