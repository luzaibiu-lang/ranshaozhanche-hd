package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// Block at the first network header, before any response bytes reach the peer.
type pausedHeaderWriter struct {
	*httptest.ResponseRecorder
	entered chan struct{}
	release chan struct{}
}

func (w *pausedHeaderWriter) WriteHeader(code int) {
	close(w.entered)
	<-w.release
	w.ResponseRecorder.WriteHeader(code)
}

func TestSlowStateResponseDoesNotBlockOtherRoom(t *testing.T) {
	world, room, firstID, _ := loadingRoom(t, false, false)
	other, err := world.store.register("other_room", "test-only-password")
	if err != nil {
		t.Fatal(err)
	}
	if err := world.command(other.ID, Command{Action: "create", Capacity: 8}); err != nil {
		t.Fatal(err)
	}
	secondRoom, _ := world.roomFor(other.ID)
	if secondRoom == nil || secondRoom.ID == room.ID {
		t.Fatal("fixture requires separate rooms")
	}
	fetch := func(credential string) *http.Request {
		req := httptest.NewRequest(http.MethodGet, "/api/state", nil)
		req.Header.Set("Authorization", "Bearer "+credential)
		return req
	}
	firstKey, secondKey := strings.Repeat("a", 64), strings.Repeat("b", 64)
	world.sessions[firstKey] = Session{firstID, time.Now().Add(time.Hour)}
	world.sessions[secondKey] = Session{other.ID, time.Now().Add(time.Hour)}
	handler := newHandler(world, "")
	slow := &pausedHeaderWriter{httptest.NewRecorder(), make(chan struct{}), make(chan struct{})}
	finished := make(chan struct{})
	round := room.Battle.Round
	go func() {
		defer close(finished)
		handler.ServeHTTP(slow, fetch(firstKey))
	}()
	released := false
	defer func() {
		if !released {
			close(slow.release)
		}
		<-finished
	}()
	select {
	case <-slow.entered:
	case <-time.After(3 * time.Second):
		t.Fatal("first room did not enter response write")
	}
	started := time.Now()
	second := httptest.NewRecorder()
	fastDone := make(chan struct{})
	go func() {
		defer close(fastDone)
		handler.ServeHTTP(second, fetch(secondKey))
	}()
	select {
	case <-fastDone:
	case <-time.After(2 * time.Second):
		close(slow.release)
		released = true
		<-fastDone
		t.Fatal("other room waited for a network write")
	}
	elapsed := time.Since(started)
	var otherState Snapshot
	if second.Code != http.StatusOK || json.Unmarshal(second.Body.Bytes(), &otherState) != nil || otherState.Room == nil || otherState.Room.ID != secondRoom.ID {
		t.Fatal("other room returned incorrect state")
	}
	world.mu.Lock()
	room.Battle.Round++
	world.version++
	world.mu.Unlock()
	close(slow.release)
	released = true
	<-finished
	var snapshot Snapshot
	if slow.Code != http.StatusOK || json.Unmarshal(slow.Body.Bytes(), &snapshot) != nil ||
		snapshot.Room == nil || snapshot.Room.Battle == nil || snapshot.Room.Battle.Round != round {
		t.Fatal("response changed while waiting to write")
	}
	t.Logf("other_room_us=%d first_snapshot_round=%d", elapsed.Microseconds(), snapshot.Room.Battle.Round)
}
