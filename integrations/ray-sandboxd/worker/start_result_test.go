// Copyright (c) 2026 Ant Group Corporation.
// SPDX-License-Identifier: Apache-2.0

package server

import (
	"context"
	"testing"

	pb "github.com/inclusionAI/sandboxd/api/runtime/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
)

const (
	testID      = "sbox-test"
	testAttempt = "0123456789abcdef0123456789abcdef"
)

type listStream struct {
	grpc.ServerTransportStream
	trailers metadata.MD
}

func (s *listStream) SetTrailer(md metadata.MD) error {
	s.trailers = md
	return nil
}

func testStart(t *testing.T, intercept grpc.UnaryServerInterceptor, attempt string, code codes.Code, action func(context.Context)) {
	t.Helper()
	req := &pb.StartRequest{SandboxID: testID, Labels: map[string]string{
		"ray-sandbox-owner": "owner", "ray-start-attempt": attempt,
	}}
	_, err := intercept(context.Background(), req, nil, func(ctx context.Context, _ any) (any, error) {
		if action != nil {
			action(ctx)
		}
		return nil, status.Error(code, "start")
	})
	if status.Code(err) != code {
		t.Errorf("Start changed status: %v", err)
	}
}

func checkList(t *testing.T, intercept grpc.UnaryServerInterceptor, id string, during func(), code codes.Code, want string) {
	t.Helper()
	stream := &listStream{}
	call := grpc.NewContextWithServerTransportStream(context.Background(), stream)
	_, err := intercept(call, &pb.ListSandboxesRequest{ID: id}, nil, func(context.Context, any) (any, error) {
		if during != nil {
			during()
		}
		return nil, status.Error(code, "list")
	})
	values := stream.trailers.Get("sandboxd-preparation-failed-attempt")
	if status.Code(err) != code || (want == "" && len(values) != 0) ||
		(want != "" && (len(values) != 1 || values[0] != want)) {
		t.Fatalf("List(%q) = %v, trailers %v, want %q", id, err, values, want)
	}
}

func TestStartResult(t *testing.T) {
	for _, tc := range []struct {
		name   string
		code   codes.Code
		action func(context.Context)
		want   string
	}{
		{"late success", codes.OK, nil, ""},
		{"duplicate", codes.AlreadyExists, rayPreparationFailed, ""},
		{"runtime timed out", codes.DeadlineExceeded, nil, ""},
		{"metadata failure and unconfirmed runtime rollback", codes.Internal, nil, ""},
		{"image pull timed out", codes.DeadlineExceeded, rayPreparationFailed, testAttempt},
	} {
		t.Run(tc.name, func(t *testing.T) {
			intercept := RayStartResults()
			start := func() { testStart(t, intercept, testAttempt, tc.code, tc.action) }
			checkList(t, intercept, testID, start, codes.NotFound, "") // snapshot predates handler return
			checkList(t, intercept, "sbox-other", nil, codes.NotFound, "")
			checkList(t, intercept, testID, nil, codes.OK, "")
			checkList(t, intercept, testID, nil, codes.Unavailable, "")
			checkList(t, intercept, testID, nil, codes.NotFound, tc.want)
		})
	}
}

func TestStartProofWaitsForRollback(t *testing.T) {
	intercept := RayStartResults()
	blocked, resume, done := make(chan struct{}), make(chan struct{}), make(chan struct{})
	go func() {
		defer close(done)
		testStart(t, intercept, testAttempt, codes.DeadlineExceeded, func(ctx context.Context) {
			rayPreparationFailed(ctx)
			close(blocked)
			<-resume
		})
	}()
	<-blocked
	checkList(t, intercept, testID, nil, codes.NotFound, "")
	close(resume)
	<-done
	checkList(t, intercept, testID, nil, codes.NotFound, testAttempt)
}

func TestRepeatedStartInvalidatesProof(t *testing.T) {
	intercept := RayStartResults()
	fail := func() { testStart(t, intercept, testAttempt, codes.DeadlineExceeded, rayPreparationFailed) }
	fail()
	checkList(t, intercept, testID, nil, codes.NotFound, testAttempt)
	checkList(t, intercept, testID, fail, codes.NotFound, "") // even when the token was reused
	testStart(t, intercept, testAttempt, codes.DeadlineExceeded, func(ctx context.Context) {
		checkList(t, intercept, testID, nil, codes.NotFound, "")
		rayPreparationFailed(ctx)
		testStart(t, intercept, testAttempt, codes.AlreadyExists, nil)
	})
	checkList(t, intercept, testID, nil, codes.NotFound, "")
	fail()
	testStart(t, intercept, "", codes.OK, nil)
	checkList(t, intercept, testID, nil, codes.NotFound, "")
}

func TestAmbiguousDispatchOrder(t *testing.T) {
	// The first call may still be waiting on admission when the second
	// reserves the ID, fails preparation, releases the ID and returns.
	intercept := RayStartResults()
	testStart(t, intercept, testAttempt, codes.OK, func(context.Context) {
		testStart(t, intercept, testAttempt, codes.DeadlineExceeded, rayPreparationFailed)
		checkList(t, intercept, testID, nil, codes.NotFound, "")
	})
	checkList(t, intercept, testID, nil, codes.NotFound, "")
}
