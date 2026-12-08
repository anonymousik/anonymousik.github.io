#!/usr/bin/env python3
"""
Darkness Rises v1.69.0 - All-in-One Bootstrap, Active Bridge, APK Patcher & Manager
===================================================================================
Samodzielne narzędzie w jednym pliku, które:
1. Generuje pełny szkielet serwera prywatnego Darkness Rises v1.69.0 w języku Go.
2. Udostępnia lokalny AKTYWNY MOSTEK (Active TCP Bridge) przekierowujący ruch z/do
   lokalnego lub docelowego endpointu z podglądem ruchu i statystykami.
3. Generuje narzędzie lokalnego patchera APK (`tools/apk_patcher_tool.py`) do inspekcji
   i modyfikacji konfiguracji/endpointów w archiwach APK/ZIP z automatycznym backupem.
4. Uruchamia panel WWW (http://127.0.0.1:8080) integrujący kontrolę serwera Go,
   zarządzanie kolejnymi aktualizacjami/patchami + rollback, aktywny mostek TCP,
   generator/uruchamiacz patchera APK oraz pełną dokumentację użycia.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import http.server
import json
import os
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

DEFAULT_HOSTS_CONTEXT = {
    "game": "Darkness Rises",
    "version": "1.69.0",
    "local_private_server": {
        "bind_addr": "0.0.0.0:9000",
        "client_host": "127.0.0.1",
        "client_port": 9000,
        "protocol_magic": "0x44523639",
        "protocol_version": "0x0169",
    },
    "active_bridge": {
        "default_listen_addr": "127.0.0.1:9010",
        "default_target_addr": "127.0.0.1:9000",
        "fallback_endpoints": [
            "127.0.0.1:9000",
            "localhost:9000",
            "127.0.0.1:9010",
        ],
    },
    "apk_patcher_defaults": {
        "default_host": "127.0.0.1",
        "default_port": 9000,
        "bridge_port": 9010,
        "known_endpoint_placeholders": [
            "original.server.host:9000",
            "auth.darknessrises.local:9000",
            "game.darknessrises.local:9000",
        ],
    },
    "sources": [
        "README_DR_V169.md",
        "pkg/protocol/server_runtime.go",
        "pkg/protocol/auth_character_service.go",
        "updates/manifest.json",
    ],
}


# ============================================================================
# Szablony plików projektu serwera Darkness Rises v1.69.0 (Go)
# ============================================================================

GO_MOD_CONTENT = """module darknessrises/v169

go 1.22
"""

MAIN_GO_CONTENT = """package main

import (
	"fmt"
	"log"
	"os"
	"os/signal"
	"syscall"
	"time"

	protocol "darknessrises/v169/pkg/protocol"
)

func envOrDefault(key, defVal string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return defVal
}

func main() {
	listenAddr := envOrDefault("DR_LISTEN_ADDR", "0.0.0.0:9000")
	savePath := envOrDefault("DR_SAVE_PATH", "./data/dr_v169_state.json")

	cfg := protocol.DefaultServerConfig()
	cfg.ListenAddr = listenAddr
	cfg.SaveFilePath = savePath
	cfg.AutoSaveInterval = 30 * time.Second

	rt := protocol.NewPrivateServerRuntime(cfg)
	rt.Store().SeedAccount("admin", "admin123", false, "")
	rt.Store().SeedAccount("player1", "pass123", false, "")

	if err := rt.Start(); err != nil {
		log.Fatalf("[SERVER] failed to start runtime: %v", err)
	}

	fmt.Printf("[SERVER] Darkness Rises v1.69.0 listening on %s (state: %s)\\n", rt.Addr(), cfg.SaveFilePath)

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	<-sigCh

	fmt.Println("[SERVER] shutting down gracefully...")
	if err := rt.Stop(); err != nil {
		log.Printf("[SERVER] stop error: %v", err)
	}
	fmt.Println("[SERVER] stopped cleanly.")
}
"""

PROTOCOL_ENGINE_GO = """package protocol

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"sync"
	"time"
)

const (
	ProtocolMagic        uint32 = 0x44523639
	ProtocolVersion      uint16 = 0x0169
	HeaderSize           int    = 20
	MaxPacketPayloadSize int    = 4 * 1024 * 1024
	MaxStreamBufferSize  int    = 16 * 1024 * 1024
	MaxStringLength      int    = 65535
)

const (
	FlagNone        uint16 = 0x0000
	FlagCompressed  uint16 = 0x0001
	FlagEncrypted   uint16 = 0x0002
	FlagRequiresAck uint16 = 0x0004
	FlagHeartbeat   uint16 = 0x0008
)

type OpCode uint32

const (
	OpUnknown             OpCode = 0x0000
	OpPingRequest         OpCode = 0x1001
	OpPingResponse        OpCode = 0x1002
	OpHandshakeRequest    OpCode = 0x1003
	OpHandshakeAccept     OpCode = 0x1004
	OpDisconnectNotify    OpCode = 0x1005
	OpAuthLoginRequest    OpCode = 0x2001
	OpAuthLoginResponse   OpCode = 0x2002
	OpCharListRequest     OpCode = 0x2010
	OpCharListResponse    OpCode = 0x2011
	OpCharSelectRequest   OpCode = 0x2012
	OpCharSelectResponse  OpCode = 0x2013
	OpCharCreateRequest   OpCode = 0x2014
	OpCharCreateResponse  OpCode = 0x2015
	OpCharDeleteRequest   OpCode = 0x2016
	OpCharDeleteResponse  OpCode = 0x2017
	OpEnterWorldRequest   OpCode = 0x3001
	OpEnterWorldResponse  OpCode = 0x3002
	OpEntitySpawnNotify   OpCode = 0x3003
	OpEntityDespawnNotify OpCode = 0x3004
	OpPlayerMoveSync      OpCode = 0x3010
	OpPlayerMoveNotify    OpCode = 0x3011
	OpCombatActionCast    OpCode = 0x3020
	OpCombatDamageEvent   OpCode = 0x3021
	OpEntityDeathNotify   OpCode = 0x3022
	OpInventoryUpdate     OpCode = 0x3030
	OpProgressionSync     OpCode = 0x3031
	OpEquipItemRequest    OpCode = 0x3032
	OpEquipItemResponse   OpCode = 0x3033
)

func (op OpCode) String() string {
	switch op {
	case OpPingRequest:
		return "OP_PING_REQUEST"
	case OpPingResponse:
		return "OP_PING_RESPONSE"
	case OpHandshakeRequest:
		return "OP_HANDSHAKE_REQUEST"
	case OpHandshakeAccept:
		return "OP_HANDSHAKE_ACCEPT"
	case OpDisconnectNotify:
		return "OP_DISCONNECT_NOTIFY"
	case OpAuthLoginRequest:
		return "OP_AUTH_LOGIN_REQUEST"
	case OpAuthLoginResponse:
		return "OP_AUTH_LOGIN_RESPONSE"
	case OpCharListRequest:
		return "OP_CHAR_LIST_REQUEST"
	case OpCharListResponse:
		return "OP_CHAR_LIST_RESPONSE"
	case OpCharSelectRequest:
		return "OP_CHAR_SELECT_REQUEST"
	case OpCharSelectResponse:
		return "OP_CHAR_SELECT_RESPONSE"
	case OpCharCreateRequest:
		return "OP_CHAR_CREATE_REQUEST"
	case OpCharCreateResponse:
		return "OP_CHAR_CREATE_RESPONSE"
	case OpCharDeleteRequest:
		return "OP_CHAR_DELETE_REQUEST"
	case OpCharDeleteResponse:
		return "OP_CHAR_DELETE_RESPONSE"
	case OpEnterWorldRequest:
		return "OP_ENTER_WORLD_REQUEST"
	case OpEnterWorldResponse:
		return "OP_ENTER_WORLD_RESPONSE"
	case OpEntitySpawnNotify:
		return "OP_ENTITY_SPAWN_NOTIFY"
	case OpEntityDespawnNotify:
		return "OP_ENTITY_DESPAWN_NOTIFY"
	case OpPlayerMoveSync:
		return "OP_PLAYER_MOVE_SYNC"
	case OpPlayerMoveNotify:
		return "OP_PLAYER_MOVE_NOTIFY"
	case OpCombatActionCast:
		return "OP_COMBAT_ACTION_CAST"
	case OpCombatDamageEvent:
		return "OP_COMBAT_DAMAGE_EVENT"
	case OpEntityDeathNotify:
		return "OP_ENTITY_DEATH_NOTIFY"
	case OpInventoryUpdate:
		return "OP_INVENTORY_UPDATE"
	case OpProgressionSync:
		return "OP_PROGRESSION_SYNC"
	case OpEquipItemRequest:
		return "OP_EQUIP_ITEM_REQUEST"
	case OpEquipItemResponse:
		return "OP_EQUIP_ITEM_RESPONSE"
	default:
		return fmt.Sprintf("OP_UNKNOWN(0x%04X)", uint32(op))
	}
}

var (
	ErrInvalidMagic       = errors.New("protocol: invalid packet magic bytes")
	ErrUnsupportedVersion = errors.New("protocol: unsupported protocol version")
	ErrPayloadTooLarge    = errors.New("protocol: packet payload exceeds maximum allowed size")
	ErrStreamBufferFull   = errors.New("protocol: connection stream buffer overflow")
	ErrBufferUnderflow    = errors.New("protocol: unexpected end of packet buffer")
	ErrStringTooLong      = errors.New("protocol: string length exceeds maximum limit")
	ErrUnknownOpCode      = errors.New("protocol: unregistered or unknown opcode")
	ErrInvalidPayloadLen  = errors.New("protocol: payload length violates opcode schema constraints")
	ErrNilPayload         = errors.New("protocol: nil payload codec")
)

type Header struct {
	Magic      uint32
	Version    uint16
	Flags      uint16
	PayloadLen uint32
	OpCode     OpCode
	SeqID      uint32
}

func (h Header) Validate() error {
	if h.Magic != ProtocolMagic {
		return fmt.Errorf("%w: got 0x%08X, expected 0x%08X", ErrInvalidMagic, h.Magic, ProtocolMagic)
	}
	if h.Version != ProtocolVersion {
		return fmt.Errorf("%w: got 0x%04X, expected 0x%04X", ErrUnsupportedVersion, h.Version, ProtocolVersion)
	}
	if int(h.PayloadLen) > MaxPacketPayloadSize {
		return fmt.Errorf("%w: got %d, max %d", ErrPayloadTooLarge, h.PayloadLen, MaxPacketPayloadSize)
	}
	return nil
}

func (h Header) HasFlag(flag uint16) bool {
	return (h.Flags & flag) != 0
}

type Packet struct {
	Header  Header
	Payload []byte
}

type PacketCodec interface {
	OpCode() OpCode
	Encode(w *Writer) error
	Decode(r *Reader) error
}

type Reader struct {
	data   []byte
	offset int
}

func NewReader(data []byte) *Reader {
	return &Reader{data: data, offset: 0}
}

func (r *Reader) Reset(data []byte) {
	r.data = data
	r.offset = 0
}

func (r *Reader) Remaining() int {
	if r.offset >= len(r.data) {
		return 0
	}
	return len(r.data) - r.offset
}

func (r *Reader) Offset() int {
	return r.offset
}

func (r *Reader) ensureAvailable(n int) error {
	if n < 0 || r.Remaining() < n {
		return fmt.Errorf("%w: need %d bytes, have %d at offset %d", ErrBufferUnderflow, n, r.Remaining(), r.offset)
	}
	return nil
}

func (r *Reader) ReadBool() (bool, error) {
	v, err := r.ReadUint8()
	return v != 0, err
}

func (r *Reader) ReadUint8() (uint8, error) {
	if err := r.ensureAvailable(1); err != nil {
		return 0, err
	}
	v := r.data[r.offset]
	r.offset++
	return v, nil
}

func (r *Reader) ReadInt8() (int8, error) {
	v, err := r.ReadUint8()
	return int8(v), err
}

func (r *Reader) ReadUint16() (uint16, error) {
	if err := r.ensureAvailable(2); err != nil {
		return 0, err
	}
	v := binary.LittleEndian.Uint16(r.data[r.offset : r.offset+2])
	r.offset += 2
	return v, nil
}

func (r *Reader) ReadInt16() (int16, error) {
	v, err := r.ReadUint16()
	return int16(v), err
}

func (r *Reader) ReadUint32() (uint32, error) {
	if err := r.ensureAvailable(4); err != nil {
		return 0, err
	}
	v := binary.LittleEndian.Uint32(r.data[r.offset : r.offset+4])
	r.offset += 4
	return v, nil
}

func (r *Reader) ReadInt32() (int32, error) {
	v, err := r.ReadUint32()
	return int32(v), err
}

func (r *Reader) ReadUint64() (uint64, error) {
	if err := r.ensureAvailable(8); err != nil {
		return 0, err
	}
	v := binary.LittleEndian.Uint64(r.data[r.offset : r.offset+8])
	r.offset += 8
	return v, nil
}

func (r *Reader) ReadInt64() (int64, error) {
	v, err := r.ReadUint64()
	return int64(v), err
}

func (r *Reader) ReadFloat32() (float32, error) {
	bits, err := r.ReadUint32()
	if err != nil {
		return 0, err
	}
	return float32FromBits(bits), nil
}

func (r *Reader) ReadFloat64() (float64, error) {
	bits, err := r.ReadUint64()
	if err != nil {
		return 0, err
	}
	return float64FromBits(bits), nil
}

func (r *Reader) ReadVarUint64() (uint64, error) {
	var result uint64
	var shift uint
	for i := 0; i < 10; i++ {
		b, err := r.ReadUint8()
		if err != nil {
			return 0, err
		}
		result |= uint64(b&0x7F) << shift
		if (b & 0x80) == 0 {
			return result, nil
		}
		shift += 7
	}
	return 0, errors.New("protocol: varint overflow")
}

func (r *Reader) ReadString() (string, error) {
	length, err := r.ReadUint16()
	if err != nil {
		return "", err
	}
	if int(length) > MaxStringLength {
		return "", fmt.Errorf("%w: got %d, max %d", ErrStringTooLong, length, MaxStringLength)
	}
	if err := r.ensureAvailable(int(length)); err != nil {
		return "", err
	}
	s := string(r.data[r.offset : r.offset+int(length)])
	r.offset += int(length)
	return s, nil
}

func (r *Reader) ReadBytes() ([]byte, error) {
	length, err := r.ReadUint32()
	if err != nil {
		return nil, err
	}
	if int(length) > MaxPacketPayloadSize {
		return nil, fmt.Errorf("%w: slice length %d exceeds max payload", ErrPayloadTooLarge, length)
	}
	if err := r.ensureAvailable(int(length)); err != nil {
		return nil, err
	}
	out := make([]byte, int(length))
	copy(out, r.data[r.offset:r.offset+int(length)])
	r.offset += int(length)
	return out, nil
}

type Writer struct {
	buf bytes.Buffer
}

func NewWriter(initialCap int) *Writer {
	w := &Writer{}
	if initialCap > 0 {
		w.buf.Grow(initialCap)
	}
	return w
}

func (w *Writer) Reset() { w.buf.Reset() }
func (w *Writer) Bytes() []byte { return w.buf.Bytes() }
func (w *Writer) Len() int { return w.buf.Len() }

func (w *Writer) WriteBool(v bool) error {
	if v {
		return w.WriteUint8(1)
	}
	return w.WriteUint8(0)
}

func (w *Writer) WriteUint8(v uint8) error { return w.buf.WriteByte(v) }
func (w *Writer) WriteInt8(v int8) error { return w.WriteUint8(uint8(v)) }

func (w *Writer) WriteUint16(v uint16) error {
	var b [2]byte
	binary.LittleEndian.PutUint16(b[:], v)
	_, err := w.buf.Write(b[:])
	return err
}

func (w *Writer) WriteInt16(v int16) error { return w.WriteUint16(uint16(v)) }

func (w *Writer) WriteUint32(v uint32) error {
	var b [4]byte
	binary.LittleEndian.PutUint32(b[:], v)
	_, err := w.buf.Write(b[:])
	return err
}

func (w *Writer) WriteInt32(v int32) error { return w.WriteUint32(uint32(v)) }

func (w *Writer) WriteUint64(v uint64) error {
	var b [8]byte
	binary.LittleEndian.PutUint64(b[:], v)
	_, err := w.buf.Write(b[:])
	return err
}

func (w *Writer) WriteInt64(v int64) error { return w.WriteUint64(uint64(v)) }
func (w *Writer) WriteFloat32(v float32) error { return w.WriteUint32(float32ToBits(v)) }
func (w *Writer) WriteFloat64(v float64) error { return w.WriteUint64(float64ToBits(v)) }

func (w *Writer) WriteVarUint64(v uint64) error {
	for v >= 0x80 {
		if err := w.WriteUint8(uint8(v) | 0x80); err != nil {
			return err
		}
		v >>= 7
	}
	return w.WriteUint8(uint8(v))
}

func (w *Writer) WriteString(s string) error {
	if len(s) > MaxStringLength {
		return fmt.Errorf("%w: string len %d > max %d", ErrStringTooLong, len(s), MaxStringLength)
	}
	if err := w.WriteUint16(uint16(len(s))); err != nil {
		return err
	}
	_, err := w.buf.WriteString(s)
	return err
}

func (w *Writer) WriteBytes(data []byte) error {
	if len(data) > MaxPacketPayloadSize {
		return fmt.Errorf("%w: bytes len %d > max %d", ErrPayloadTooLarge, len(data), MaxPacketPayloadSize)
	}
	if err := w.WriteUint32(uint32(len(data))); err != nil {
		return err
	}
	_, err := w.buf.Write(data)
	return err
}

func EncodeHeader(h Header, dst []byte) error {
	if len(dst) < HeaderSize {
		return fmt.Errorf("%w: header buffer too small (%d < %d)", ErrBufferUnderflow, len(dst), HeaderSize)
	}
	if err := h.Validate(); err != nil {
		return err
	}
	binary.LittleEndian.PutUint32(dst[0:4], h.Magic)
	binary.LittleEndian.PutUint16(dst[4:6], h.Version)
	binary.LittleEndian.PutUint16(dst[6:8], h.Flags)
	binary.LittleEndian.PutUint32(dst[8:12], h.PayloadLen)
	binary.LittleEndian.PutUint32(dst[12:16], uint32(h.OpCode))
	binary.LittleEndian.PutUint32(dst[16:20], h.SeqID)
	return nil
}

func DecodeHeader(src []byte) (Header, error) {
	if len(src) < HeaderSize {
		return Header{}, fmt.Errorf("%w: need %d bytes for header, got %d", ErrBufferUnderflow, HeaderSize, len(src))
	}
	h := Header{
		Magic:      binary.LittleEndian.Uint32(src[0:4]),
		Version:    binary.LittleEndian.Uint16(src[4:6]),
		Flags:      binary.LittleEndian.Uint16(src[6:8]),
		PayloadLen: binary.LittleEndian.Uint32(src[8:12]),
		OpCode:     OpCode(binary.LittleEndian.Uint32(src[12:16])),
		SeqID:      binary.LittleEndian.Uint32(src[16:20]),
	}
	if err := h.Validate(); err != nil {
		return Header{}, err
	}
	return h, nil
}

func FramePacket(op OpCode, seqID uint32, flags uint16, payload []byte) ([]byte, error) {
	if len(payload) > MaxPacketPayloadSize {
		return nil, fmt.Errorf("%w: payload size %d exceeds %d", ErrPayloadTooLarge, len(payload), MaxPacketPayloadSize)
	}
	h := Header{
		Magic:      ProtocolMagic,
		Version:    ProtocolVersion,
		Flags:      flags,
		PayloadLen: uint32(len(payload)),
		OpCode:     op,
		SeqID:      seqID,
	}
	frame := make([]byte, HeaderSize+len(payload))
	if err := EncodeHeader(h, frame[:HeaderSize]); err != nil {
		return nil, err
	}
	copy(frame[HeaderSize:], payload)
	return frame, nil
}

func EncodeCodec(codec PacketCodec, seqID uint32, flags uint16) ([]byte, error) {
	if codec == nil {
		return nil, ErrNilPayload
	}
	w := writerPool.Get().(*Writer)
	w.Reset()
	defer writerPool.Put(w)

	if err := codec.Encode(w); err != nil {
		return nil, fmt.Errorf("protocol: failed encoding %s: %w", codec.OpCode(), err)
	}
	return FramePacket(codec.OpCode(), seqID, flags, w.Bytes())
}

type StreamAssembler struct {
	buf     []byte
	maxSize int
}

func NewStreamAssembler(initialCap, maxSize int) *StreamAssembler {
	if initialCap <= 0 {
		initialCap = 4096
	}
	if maxSize <= 0 {
		maxSize = MaxStreamBufferSize
	}
	return &StreamAssembler{
		buf:     make([]byte, 0, initialCap),
		maxSize: maxSize,
	}
}

func (sa *StreamAssembler) Append(chunk []byte) error {
	if len(chunk) == 0 {
		return nil
	}
	if len(sa.buf)+len(chunk) > sa.maxSize {
		return fmt.Errorf("%w: current=%d, incoming=%d, max=%d", ErrStreamBufferFull, len(sa.buf), len(chunk), sa.maxSize)
	}
	sa.buf = append(sa.buf, chunk...)
	return nil
}

func (sa *StreamAssembler) BufferedLen() int { return len(sa.buf) }

func (sa *StreamAssembler) NextPacket() (*Packet, bool, error) {
	if len(sa.buf) < HeaderSize {
		return nil, false, nil
	}
	hdr, err := DecodeHeader(sa.buf[:HeaderSize])
	if err != nil {
		return nil, false, err
	}
	totalFrameSize := HeaderSize + int(hdr.PayloadLen)
	if len(sa.buf) < totalFrameSize {
		return nil, false, nil
	}
	payloadCopy := make([]byte, int(hdr.PayloadLen))
	copy(payloadCopy, sa.buf[HeaderSize:totalFrameSize])

	remaining := len(sa.buf) - totalFrameSize
	if remaining > 0 {
		copy(sa.buf, sa.buf[totalFrameSize:])
	}
	sa.buf = sa.buf[:remaining]

	return &Packet{Header: hdr, Payload: payloadCopy}, true, nil
}

func (sa *StreamAssembler) DrainAll() ([]*Packet, error) {
	var packets []*Packet
	for {
		pkt, ok, err := sa.NextPacket()
		if err != nil {
			return packets, err
		}
		if !ok {
			break
		}
		packets = append(packets, pkt)
	}
	return packets, nil
}

func (sa *StreamAssembler) ReadFromReader(r io.Reader, scratch []byte) ([]*Packet, error) {
	if len(scratch) == 0 {
		scratch = make([]byte, 4096)
	}
	n, err := r.Read(scratch)
	if n > 0 {
		if appendErr := sa.Append(scratch[:n]); appendErr != nil {
			return nil, appendErr
		}
	}
	pkts, drainErr := sa.DrainAll()
	if drainErr != nil {
		return pkts, drainErr
	}
	return pkts, err
}

type PacketSchema struct {
	OpCode       OpCode
	MinPayload   int
	MaxPayload   int
	RequiresAuth bool
	Factory      func() PacketCodec
}

func (s PacketSchema) ValidateLength(payloadLen int) error {
	if payloadLen < s.MinPayload {
		return fmt.Errorf("%w: opcode %s requires at least %d payload bytes, got %d",
			ErrInvalidPayloadLen, s.OpCode, s.MinPayload, payloadLen)
	}
	if s.MaxPayload >= 0 && payloadLen > s.MaxPayload {
		return fmt.Errorf("%w: opcode %s allows at most %d payload bytes, got %d",
			ErrInvalidPayloadLen, s.OpCode, s.MaxPayload, payloadLen)
	}
	return nil
}

type Registry struct {
	mu      sync.RWMutex
	schemas map[OpCode]PacketSchema
}

func NewRegistry() *Registry {
	reg := &Registry{schemas: make(map[OpCode]PacketSchema)}
	reg.registerDefaults()
	return reg
}

func (reg *Registry) Register(schema PacketSchema) {
	reg.mu.Lock()
	defer reg.mu.Unlock()
	if schema.MaxPayload == 0 && schema.MinPayload == 0 {
		schema.MaxPayload = -1
	}
	reg.schemas[schema.OpCode] = schema
}

func (reg *Registry) Get(op OpCode) (PacketSchema, bool) {
	reg.mu.RLock()
	defer reg.mu.RUnlock()
	sc, ok := reg.schemas[op]
	return sc, ok
}

func (reg *Registry) DecodePacket(pkt *Packet) (PacketCodec, error) {
	if pkt == nil {
		return nil, errors.New("protocol: nil packet")
	}
	if err := pkt.Header.Validate(); err != nil {
		return nil, err
	}
	schema, ok := reg.Get(pkt.Header.OpCode)
	if !ok {
		return nil, fmt.Errorf("%w: %s", ErrUnknownOpCode, pkt.Header.OpCode)
	}
	if err := schema.ValidateLength(len(pkt.Payload)); err != nil {
		return nil, err
	}
	if schema.Factory == nil {
		return nil, fmt.Errorf("protocol: no codec factory registered for %s", pkt.Header.OpCode)
	}
	codec := schema.Factory()
	r := readerPool.Get().(*Reader)
	r.Reset(pkt.Payload)
	defer readerPool.Put(r)

	if err := codec.Decode(r); err != nil {
		return nil, fmt.Errorf("protocol: failed decoding payload for %s: %w", pkt.Header.OpCode, err)
	}
	return codec, nil
}

func (reg *Registry) registerDefaults() {
	reg.Register(PacketSchema{OpCode: OpPingRequest, MinPayload: 8, MaxPayload: 8, Factory: func() PacketCodec { return &PingRequestPacket{} }})
	reg.Register(PacketSchema{OpCode: OpPingResponse, MinPayload: 16, MaxPayload: 16, Factory: func() PacketCodec { return &PingResponsePacket{} }})
	reg.Register(PacketSchema{OpCode: OpHandshakeRequest, MinPayload: 10, MaxPayload: 4096, Factory: func() PacketCodec { return &HandshakeRequestPacket{} }})
	reg.Register(PacketSchema{OpCode: OpHandshakeAccept, MinPayload: 17, MaxPayload: 4096, Factory: func() PacketCodec { return &HandshakeAcceptPacket{} }})
	reg.Register(PacketSchema{OpCode: OpAuthLoginRequest, MinPayload: 6, MaxPayload: 2048, Factory: func() PacketCodec { return &AuthLoginRequestPacket{} }})
	reg.Register(PacketSchema{OpCode: OpAuthLoginResponse, MinPayload: 5, MaxPayload: 1024, Factory: func() PacketCodec { return &AuthLoginResponsePacket{} }})
	reg.Register(PacketSchema{OpCode: OpCharListRequest, MinPayload: 0, MaxPayload: 16, RequiresAuth: true, Factory: func() PacketCodec { return &CharListRequestPacket{} }})
	reg.Register(PacketSchema{OpCode: OpCharListResponse, MinPayload: 4, MaxPayload: 65536, RequiresAuth: true, Factory: func() PacketCodec { return &CharListResponsePacket{} }})
	reg.Register(PacketSchema{OpCode: OpCharCreateRequest, MinPayload: 5, MaxPayload: 1024, RequiresAuth: true, Factory: func() PacketCodec { return &CharCreateRequestPacket{} }})
	reg.Register(PacketSchema{OpCode: OpCharCreateResponse, MinPayload: 12, MaxPayload: 512, RequiresAuth: true, Factory: func() PacketCodec { return &CharCreateResponsePacket{} }})
	reg.Register(PacketSchema{OpCode: OpCharSelectRequest, MinPayload: 8, MaxPayload: 16, RequiresAuth: true, Factory: func() PacketCodec { return &CharSelectRequestPacket{} }})
	reg.Register(PacketSchema{OpCode: OpCharSelectResponse, MinPayload: 16, MaxPayload: 512, RequiresAuth: true, Factory: func() PacketCodec { return &CharSelectResponsePacket{} }})
	reg.Register(PacketSchema{OpCode: OpCharDeleteRequest, MinPayload: 8, MaxPayload: 16, RequiresAuth: true, Factory: func() PacketCodec { return &CharDeleteRequestPacket{} }})
	reg.Register(PacketSchema{OpCode: OpCharDeleteResponse, MinPayload: 12, MaxPayload: 256, RequiresAuth: true, Factory: func() PacketCodec { return &CharDeleteResponsePacket{} }})
	reg.Register(PacketSchema{OpCode: OpEnterWorldRequest, MinPayload: 8, MaxPayload: 64, RequiresAuth: true, Factory: func() PacketCodec { return &EnterWorldRequestPacket{} }})
	reg.Register(PacketSchema{OpCode: OpEnterWorldResponse, MinPayload: 28, MaxPayload: 512, RequiresAuth: true, Factory: func() PacketCodec { return &EnterWorldResponsePacket{} }})
	reg.Register(PacketSchema{OpCode: OpEntitySpawnNotify, MinPayload: 24, MaxPayload: 512, RequiresAuth: true, Factory: func() PacketCodec { return &EntitySpawnNotifyPacket{} }})
	reg.Register(PacketSchema{OpCode: OpEntityDespawnNotify, MinPayload: 9, MaxPayload: 32, RequiresAuth: true, Factory: func() PacketCodec { return &EntityDespawnNotifyPacket{} }})
	reg.Register(PacketSchema{OpCode: OpPlayerMoveSync, MinPayload: 22, MaxPayload: 32, RequiresAuth: true, Factory: func() PacketCodec { return &PlayerMoveSyncPacket{} }})
	reg.Register(PacketSchema{OpCode: OpPlayerMoveNotify, MinPayload: 22, MaxPayload: 32, RequiresAuth: true, Factory: func() PacketCodec { return &PlayerMoveNotifyPacket{} }})
	reg.Register(PacketSchema{OpCode: OpCombatActionCast, MinPayload: 20, MaxPayload: 64, RequiresAuth: true, Factory: func() PacketCodec { return &CombatActionCastPacket{} }})
	reg.Register(PacketSchema{OpCode: OpCombatDamageEvent, MinPayload: 28, MaxPayload: 64, RequiresAuth: true, Factory: func() PacketCodec { return &CombatDamageEventPacket{} }})
	reg.Register(PacketSchema{OpCode: OpEntityDeathNotify, MinPayload: 16, MaxPayload: 32, RequiresAuth: true, Factory: func() PacketCodec { return &EntityDeathNotifyPacket{} }})
	reg.Register(PacketSchema{OpCode: OpInventoryUpdate, MinPayload: 8, MaxPayload: 65536, RequiresAuth: true, Factory: func() PacketCodec { return &InventoryUpdatePacket{} }})
	reg.Register(PacketSchema{OpCode: OpProgressionSync, MinPayload: 24, MaxPayload: 128, RequiresAuth: true, Factory: func() PacketCodec { return &ProgressionSyncPacket{} }})
	reg.Register(PacketSchema{OpCode: OpEquipItemRequest, MinPayload: 12, MaxPayload: 32, RequiresAuth: true, Factory: func() PacketCodec { return &EquipItemRequestPacket{} }})
	reg.Register(PacketSchema{OpCode: OpEquipItemResponse, MinPayload: 24, MaxPayload: 64, RequiresAuth: true, Factory: func() PacketCodec { return &EquipItemResponsePacket{} }})
}

type PingRequestPacket struct{ ClientTimestampMs uint64 }
func (p *PingRequestPacket) OpCode() OpCode { return OpPingRequest }
func (p *PingRequestPacket) Encode(w *Writer) error { return w.WriteUint64(p.ClientTimestampMs) }
func (p *PingRequestPacket) Decode(r *Reader) error {
	v, err := r.ReadUint64()
	p.ClientTimestampMs = v
	return err
}

type PingResponsePacket struct {
	ClientTimestampMs uint64
	ServerTimestampMs uint64
}
func (p *PingResponsePacket) OpCode() OpCode { return OpPingResponse }
func (p *PingResponsePacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.ClientTimestampMs); err != nil {
		return err
	}
	return w.WriteUint64(p.ServerTimestampMs)
}
func (p *PingResponsePacket) Decode(r *Reader) error {
	var err error
	if p.ClientTimestampMs, err = r.ReadUint64(); err != nil {
		return err
	}
	p.ServerTimestampMs, err = r.ReadUint64()
	return err
}

type HandshakeRequestPacket struct {
	ClientBuild uint32
	PlatformID  uint8
	RegionCode  string
}
func (p *HandshakeRequestPacket) OpCode() OpCode { return OpHandshakeRequest }
func (p *HandshakeRequestPacket) Encode(w *Writer) error {
	if err := w.WriteUint32(p.ClientBuild); err != nil {
		return err
	}
	if err := w.WriteUint8(p.PlatformID); err != nil {
		return err
	}
	return w.WriteString(p.RegionCode)
}
func (p *HandshakeRequestPacket) Decode(r *Reader) error {
	var err error
	if p.ClientBuild, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.PlatformID, err = r.ReadUint8(); err != nil {
		return err
	}
	p.RegionCode, err = r.ReadString()
	return err
}

type HandshakeAcceptPacket struct {
	SessionID         uint64
	ServerEpochSec    uint64
	EncryptionEnabled bool
	ServerBuildTag    string
}
func (p *HandshakeAcceptPacket) OpCode() OpCode { return OpHandshakeAccept }
func (p *HandshakeAcceptPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.SessionID); err != nil {
		return err
	}
	if err := w.WriteUint64(p.ServerEpochSec); err != nil {
		return err
	}
	if err := w.WriteBool(p.EncryptionEnabled); err != nil {
		return err
	}
	return w.WriteString(p.ServerBuildTag)
}
func (p *HandshakeAcceptPacket) Decode(r *Reader) error {
	var err error
	if p.SessionID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.ServerEpochSec, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.EncryptionEnabled, err = r.ReadBool(); err != nil {
		return err
	}
	p.ServerBuildTag, err = r.ReadString()
	return err
}

type AuthLoginRequestPacket struct {
	AccountID string
	AuthToken string
}
func (p *AuthLoginRequestPacket) OpCode() OpCode { return OpAuthLoginRequest }
func (p *AuthLoginRequestPacket) Encode(w *Writer) error {
	if err := w.WriteString(p.AccountID); err != nil {
		return err
	}
	return w.WriteString(p.AuthToken)
}
func (p *AuthLoginRequestPacket) Decode(r *Reader) error {
	var err error
	if p.AccountID, err = r.ReadString(); err != nil {
		return err
	}
	p.AuthToken, err = r.ReadString()
	return err
}

type AuthLoginResponsePacket struct {
	ResultCode uint32
	UserUID    uint64
	WorldToken string
}
func (p *AuthLoginResponsePacket) OpCode() OpCode { return OpAuthLoginResponse }
func (p *AuthLoginResponsePacket) Encode(w *Writer) error {
	if err := w.WriteUint32(p.ResultCode); err != nil {
		return err
	}
	if err := w.WriteUint64(p.UserUID); err != nil {
		return err
	}
	return w.WriteString(p.WorldToken)
}
func (p *AuthLoginResponsePacket) Decode(r *Reader) error {
	var err error
	if p.ResultCode, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.UserUID, err = r.ReadUint64(); err != nil {
		return err
	}
	p.WorldToken, err = r.ReadString()
	return err
}

type CharListRequestPacket struct{}
func (p *CharListRequestPacket) OpCode() OpCode { return OpCharListRequest }
func (p *CharListRequestPacket) Encode(w *Writer) error { return nil }
func (p *CharListRequestPacket) Decode(r *Reader) error { return nil }

type CharacterSummaryPacket struct {
	CharID       uint64
	Name         string
	ClassID      uint8
	Level        uint16
	CombatPower  uint32
	LastZoneID   uint32
	AppearanceID uint32
}
func (c *CharacterSummaryPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(c.CharID); err != nil {
		return err
	}
	if err := w.WriteString(c.Name); err != nil {
		return err
	}
	if err := w.WriteUint8(c.ClassID); err != nil {
		return err
	}
	if err := w.WriteUint16(c.Level); err != nil {
		return err
	}
	if err := w.WriteUint32(c.CombatPower); err != nil {
		return err
	}
	if err := w.WriteUint32(c.LastZoneID); err != nil {
		return err
	}
	return w.WriteUint32(c.AppearanceID)
}
func (c *CharacterSummaryPacket) Decode(r *Reader) error {
	var err error
	if c.CharID, err = r.ReadUint64(); err != nil {
		return err
	}
	if c.Name, err = r.ReadString(); err != nil {
		return err
	}
	if c.ClassID, err = r.ReadUint8(); err != nil {
		return err
	}
	if c.Level, err = r.ReadUint16(); err != nil {
		return err
	}
	if c.CombatPower, err = r.ReadUint32(); err != nil {
		return err
	}
	if c.LastZoneID, err = r.ReadUint32(); err != nil {
		return err
	}
	c.AppearanceID, err = r.ReadUint32()
	return err
}

type CharListResponsePacket struct {
	ResultCode uint32
	MaxSlots   uint8
	Characters []CharacterSummaryPacket
}
func (p *CharListResponsePacket) OpCode() OpCode { return OpCharListResponse }
func (p *CharListResponsePacket) Encode(w *Writer) error {
	if err := w.WriteUint32(p.ResultCode); err != nil {
		return err
	}
	if err := w.WriteUint8(p.MaxSlots); err != nil {
		return err
	}
	if err := w.WriteUint16(uint16(len(p.Characters))); err != nil {
		return err
	}
	for i := range p.Characters {
		if err := p.Characters[i].Encode(w); err != nil {
			return err
		}
	}
	return nil
}
func (p *CharListResponsePacket) Decode(r *Reader) error {
	var err error
	if p.ResultCode, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.MaxSlots, err = r.ReadUint8(); err != nil {
		return err
	}
	count, err := r.ReadUint16()
	if err != nil {
		return err
	}
	p.Characters = make([]CharacterSummaryPacket, 0, count)
	for i := uint16(0); i < count; i++ {
		var cs CharacterSummaryPacket
		if err := cs.Decode(r); err != nil {
			return err
		}
		p.Characters = append(p.Characters, cs)
	}
	return nil
}

type CharCreateRequestPacket struct {
	Name         string
	ClassID      uint8
	AppearanceID uint32
}
func (p *CharCreateRequestPacket) OpCode() OpCode { return OpCharCreateRequest }
func (p *CharCreateRequestPacket) Encode(w *Writer) error {
	if err := w.WriteString(p.Name); err != nil {
		return err
	}
	if err := w.WriteUint8(p.ClassID); err != nil {
		return err
	}
	return w.WriteUint32(p.AppearanceID)
}
func (p *CharCreateRequestPacket) Decode(r *Reader) error {
	var err error
	if p.Name, err = r.ReadString(); err != nil {
		return err
	}
	if p.ClassID, err = r.ReadUint8(); err != nil {
		return err
	}
	p.AppearanceID, err = r.ReadUint32()
	return err
}

type CharCreateResponsePacket struct {
	ResultCode uint32
	Character  CharacterSummaryPacket
}
func (p *CharCreateResponsePacket) OpCode() OpCode { return OpCharCreateResponse }
func (p *CharCreateResponsePacket) Encode(w *Writer) error {
	if err := w.WriteUint32(p.ResultCode); err != nil {
		return err
	}
	return p.Character.Encode(w)
}
func (p *CharCreateResponsePacket) Decode(r *Reader) error {
	var err error
	if p.ResultCode, err = r.ReadUint32(); err != nil {
		return err
	}
	return p.Character.Decode(r)
}

type CharSelectRequestPacket struct{ CharID uint64 }
func (p *CharSelectRequestPacket) OpCode() OpCode { return OpCharSelectRequest }
func (p *CharSelectRequestPacket) Encode(w *Writer) error { return w.WriteUint64(p.CharID) }
func (p *CharSelectRequestPacket) Decode(r *Reader) error {
	v, err := r.ReadUint64()
	p.CharID = v
	return err
}

type CharSelectResponsePacket struct {
	ResultCode uint32
	CharID     uint64
	EntityID   uint64
	ZoneID     uint32
	ChannelID  uint32
}
func (p *CharSelectResponsePacket) OpCode() OpCode { return OpCharSelectResponse }
func (p *CharSelectResponsePacket) Encode(w *Writer) error {
	if err := w.WriteUint32(p.ResultCode); err != nil {
		return err
	}
	if err := w.WriteUint64(p.CharID); err != nil {
		return err
	}
	if err := w.WriteUint64(p.EntityID); err != nil {
		return err
	}
	if err := w.WriteUint32(p.ZoneID); err != nil {
		return err
	}
	return w.WriteUint32(p.ChannelID)
}
func (p *CharSelectResponsePacket) Decode(r *Reader) error {
	var err error
	if p.ResultCode, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.CharID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.EntityID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.ZoneID, err = r.ReadUint32(); err != nil {
		return err
	}
	p.ChannelID, err = r.ReadUint32()
	return err
}

type CharDeleteRequestPacket struct{ CharID uint64 }
func (p *CharDeleteRequestPacket) OpCode() OpCode { return OpCharDeleteRequest }
func (p *CharDeleteRequestPacket) Encode(w *Writer) error { return w.WriteUint64(p.CharID) }
func (p *CharDeleteRequestPacket) Decode(r *Reader) error {
	v, err := r.ReadUint64()
	p.CharID = v
	return err
}

type CharDeleteResponsePacket struct {
	ResultCode uint32
	CharID     uint64
}
func (p *CharDeleteResponsePacket) OpCode() OpCode { return OpCharDeleteResponse }
func (p *CharDeleteResponsePacket) Encode(w *Writer) error {
	if err := w.WriteUint32(p.ResultCode); err != nil {
		return err
	}
	return w.WriteUint64(p.CharID)
}
func (p *CharDeleteResponsePacket) Decode(r *Reader) error {
	var err error
	if p.ResultCode, err = r.ReadUint32(); err != nil {
		return err
	}
	p.CharID, err = r.ReadUint64()
	return err
}

type EnterWorldRequestPacket struct {
	CharID   uint64
	EntityID uint64
}
func (p *EnterWorldRequestPacket) OpCode() OpCode { return OpEnterWorldRequest }
func (p *EnterWorldRequestPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.CharID); err != nil {
		return err
	}
	return w.WriteUint64(p.EntityID)
}
func (p *EnterWorldRequestPacket) Decode(r *Reader) error {
	var err error
	if p.CharID, err = r.ReadUint64(); err != nil {
		return err
	}
	p.EntityID, err = r.ReadUint64()
	return err
}

type EnterWorldResponsePacket struct {
	ResultCode uint32
	CharID     uint64
	EntityID   uint64
	ZoneID     uint32
	SpawnX     float32
	SpawnY     float32
	SpawnZ     float32
	SpawnYaw   float32
}
func (p *EnterWorldResponsePacket) OpCode() OpCode { return OpEnterWorldResponse }
func (p *EnterWorldResponsePacket) Encode(w *Writer) error {
	if err := w.WriteUint32(p.ResultCode); err != nil {
		return err
	}
	if err := w.WriteUint64(p.CharID); err != nil {
		return err
	}
	if err := w.WriteUint64(p.EntityID); err != nil {
		return err
	}
	if err := w.WriteUint32(p.ZoneID); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.SpawnX); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.SpawnY); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.SpawnZ); err != nil {
		return err
	}
	return w.WriteFloat32(p.SpawnYaw)
}
func (p *EnterWorldResponsePacket) Decode(r *Reader) error {
	var err error
	if p.ResultCode, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.CharID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.EntityID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.ZoneID, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.SpawnX, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.SpawnY, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.SpawnZ, err = r.ReadFloat32(); err != nil {
		return err
	}
	p.SpawnYaw, err = r.ReadFloat32()
	return err
}

type EntitySpawnNotifyPacket struct {
	EntityID     uint64
	CharID       uint64
	Name         string
	EntityType   uint8
	ClassOrMobID uint32
	Level        uint16
	HP           uint32
	MaxHP        uint32
	PosX         float32
	PosY         float32
	PosZ         float32
	Yaw          float32
}
func (p *EntitySpawnNotifyPacket) OpCode() OpCode { return OpEntitySpawnNotify }
func (p *EntitySpawnNotifyPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.EntityID); err != nil {
		return err
	}
	if err := w.WriteUint64(p.CharID); err != nil {
		return err
	}
	if err := w.WriteString(p.Name); err != nil {
		return err
	}
	if err := w.WriteUint8(p.EntityType); err != nil {
		return err
	}
	if err := w.WriteUint32(p.ClassOrMobID); err != nil {
		return err
	}
	if err := w.WriteUint16(p.Level); err != nil {
		return err
	}
	if err := w.WriteUint32(p.HP); err != nil {
		return err
	}
	if err := w.WriteUint32(p.MaxHP); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.PosX); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.PosY); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.PosZ); err != nil {
		return err
	}
	return w.WriteFloat32(p.Yaw)
}
func (p *EntitySpawnNotifyPacket) Decode(r *Reader) error {
	var err error
	if p.EntityID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.CharID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.Name, err = r.ReadString(); err != nil {
		return err
	}
	if p.EntityType, err = r.ReadUint8(); err != nil {
		return err
	}
	if p.ClassOrMobID, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.Level, err = r.ReadUint16(); err != nil {
		return err
	}
	if p.HP, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.MaxHP, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.PosX, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.PosY, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.PosZ, err = r.ReadFloat32(); err != nil {
		return err
	}
	p.Yaw, err = r.ReadFloat32()
	return err
}

type EntityDespawnNotifyPacket struct {
	EntityID uint64
	Reason   uint8
}
func (p *EntityDespawnNotifyPacket) OpCode() OpCode { return OpEntityDespawnNotify }
func (p *EntityDespawnNotifyPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.EntityID); err != nil {
		return err
	}
	return w.WriteUint8(p.Reason)
}
func (p *EntityDespawnNotifyPacket) Decode(r *Reader) error {
	var err error
	if p.EntityID, err = r.ReadUint64(); err != nil {
		return err
	}
	p.Reason, err = r.ReadUint8()
	return err
}

type PlayerMoveSyncPacket struct {
	EntityID   uint64
	PosX       float32
	PosY       float32
	PosZ       float32
	Yaw        float32
	MoveFlags  uint8
	ClientTick uint32
}
func (p *PlayerMoveSyncPacket) OpCode() OpCode { return OpPlayerMoveSync }
func (p *PlayerMoveSyncPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.EntityID); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.PosX); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.PosY); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.PosZ); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.Yaw); err != nil {
		return err
	}
	if err := w.WriteUint8(p.MoveFlags); err != nil {
		return err
	}
	return w.WriteUint32(p.ClientTick)
}
func (p *PlayerMoveSyncPacket) Decode(r *Reader) error {
	var err error
	if p.EntityID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.PosX, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.PosY, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.PosZ, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.Yaw, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.MoveFlags, err = r.ReadUint8(); err != nil {
		return err
	}
	p.ClientTick, err = r.ReadUint32()
	return err
}

type PlayerMoveNotifyPacket struct {
	EntityID   uint64
	PosX       float32
	PosY       float32
	PosZ       float32
	Yaw        float32
	MoveFlags  uint8
	ServerTick uint32
}
func (p *PlayerMoveNotifyPacket) OpCode() OpCode { return OpPlayerMoveNotify }
func (p *PlayerMoveNotifyPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.EntityID); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.PosX); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.PosY); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.PosZ); err != nil {
		return err
	}
	if err := w.WriteFloat32(p.Yaw); err != nil {
		return err
	}
	if err := w.WriteUint8(p.MoveFlags); err != nil {
		return err
	}
	return w.WriteUint32(p.ServerTick)
}
func (p *PlayerMoveNotifyPacket) Decode(r *Reader) error {
	var err error
	if p.EntityID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.PosX, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.PosY, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.PosZ, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.Yaw, err = r.ReadFloat32(); err != nil {
		return err
	}
	if p.MoveFlags, err = r.ReadUint8(); err != nil {
		return err
	}
	p.ServerTick, err = r.ReadUint32()
	return err
}

type CombatActionCastPacket struct {
	CasterID   uint64
	TargetID   uint64
	SkillID    uint32
	ClientTick uint32
}
func (p *CombatActionCastPacket) OpCode() OpCode { return OpCombatActionCast }
func (p *CombatActionCastPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.CasterID); err != nil {
		return err
	}
	if err := w.WriteUint64(p.TargetID); err != nil {
		return err
	}
	if err := w.WriteUint32(p.SkillID); err != nil {
		return err
	}
	return w.WriteUint32(p.ClientTick)
}
func (p *CombatActionCastPacket) Decode(r *Reader) error {
	var err error
	if p.CasterID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.TargetID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.SkillID, err = r.ReadUint32(); err != nil {
		return err
	}
	p.ClientTick, err = r.ReadUint32()
	return err
}

type CombatDamageEventPacket struct {
	CasterID    uint64
	TargetID    uint64
	SkillID     uint32
	Damage      uint32
	IsCritical  bool
	RemainingHP uint32
	MaxHP       uint32
}
func (p *CombatDamageEventPacket) OpCode() OpCode { return OpCombatDamageEvent }
func (p *CombatDamageEventPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.CasterID); err != nil {
		return err
	}
	if err := w.WriteUint64(p.TargetID); err != nil {
		return err
	}
	if err := w.WriteUint32(p.SkillID); err != nil {
		return err
	}
	if err := w.WriteUint32(p.Damage); err != nil {
		return err
	}
	if err := w.WriteBool(p.IsCritical); err != nil {
		return err
	}
	if err := w.WriteUint32(p.RemainingHP); err != nil {
		return err
	}
	return w.WriteUint32(p.MaxHP)
}
func (p *CombatDamageEventPacket) Decode(r *Reader) error {
	var err error
	if p.CasterID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.TargetID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.SkillID, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.Damage, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.IsCritical, err = r.ReadBool(); err != nil {
		return err
	}
	if p.RemainingHP, err = r.ReadUint32(); err != nil {
		return err
	}
	p.MaxHP, err = r.ReadUint32()
	return err
}

type EntityDeathNotifyPacket struct {
	EntityID uint64
	KillerID uint64
}
func (p *EntityDeathNotifyPacket) OpCode() OpCode { return OpEntityDeathNotify }
func (p *EntityDeathNotifyPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.EntityID); err != nil {
		return err
	}
	return w.WriteUint64(p.KillerID)
}
func (p *EntityDeathNotifyPacket) Decode(r *Reader) error {
	var err error
	if p.EntityID, err = r.ReadUint64(); err != nil {
		return err
	}
	p.KillerID, err = r.ReadUint64()
	return err
}

type InventoryItemPacket struct {
	ItemUID      uint64
	ItemTemplate uint32
	Count        uint32
	EnhanceLvl   uint16
	Equipped     bool
	PowerBonus   uint32
}
func (it *InventoryItemPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(it.ItemUID); err != nil {
		return err
	}
	if err := w.WriteUint32(it.ItemTemplate); err != nil {
		return err
	}
	if err := w.WriteUint32(it.Count); err != nil {
		return err
	}
	if err := w.WriteUint16(it.EnhanceLvl); err != nil {
		return err
	}
	if err := w.WriteBool(it.Equipped); err != nil {
		return err
	}
	return w.WriteUint32(it.PowerBonus)
}
func (it *InventoryItemPacket) Decode(r *Reader) error {
	var err error
	if it.ItemUID, err = r.ReadUint64(); err != nil {
		return err
	}
	if it.ItemTemplate, err = r.ReadUint32(); err != nil {
		return err
	}
	if it.Count, err = r.ReadUint32(); err != nil {
		return err
	}
	if it.EnhanceLvl, err = r.ReadUint16(); err != nil {
		return err
	}
	if it.Equipped, err = r.ReadBool(); err != nil {
		return err
	}
	it.PowerBonus, err = r.ReadUint32()
	return err
}

type InventoryUpdatePacket struct {
	CharID uint64
	Gold   uint64
	Gems   uint32
	Items  []InventoryItemPacket
}
func (p *InventoryUpdatePacket) OpCode() OpCode { return OpInventoryUpdate }
func (p *InventoryUpdatePacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.CharID); err != nil {
		return err
	}
	if err := w.WriteUint64(p.Gold); err != nil {
		return err
	}
	if err := w.WriteUint32(p.Gems); err != nil {
		return err
	}
	if err := w.WriteUint16(uint16(len(p.Items))); err != nil {
		return err
	}
	for i := range p.Items {
		if err := p.Items[i].Encode(w); err != nil {
			return err
		}
	}
	return nil
}
func (p *InventoryUpdatePacket) Decode(r *Reader) error {
	var err error
	if p.CharID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.Gold, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.Gems, err = r.ReadUint32(); err != nil {
		return err
	}
	count, err := r.ReadUint16()
	if err != nil {
		return err
	}
	p.Items = make([]InventoryItemPacket, 0, count)
	for i := uint16(0); i < count; i++ {
		var item InventoryItemPacket
		if err := item.Decode(r); err != nil {
			return err
		}
		p.Items = append(p.Items, item)
	}
	return nil
}

type ProgressionSyncPacket struct {
	CharID      uint64
	Level       uint16
	Exp         uint64
	NextLevelXP uint64
	CombatPower uint32
	MaxHP       uint32
	AttackPower uint32
	Defense     uint32
}
func (p *ProgressionSyncPacket) OpCode() OpCode { return OpProgressionSync }
func (p *ProgressionSyncPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.CharID); err != nil {
		return err
	}
	if err := w.WriteUint16(p.Level); err != nil {
		return err
	}
	if err := w.WriteUint64(p.Exp); err != nil {
		return err
	}
	if err := w.WriteUint64(p.NextLevelXP); err != nil {
		return err
	}
	if err := w.WriteUint32(p.CombatPower); err != nil {
		return err
	}
	if err := w.WriteUint32(p.MaxHP); err != nil {
		return err
	}
	if err := w.WriteUint32(p.AttackPower); err != nil {
		return err
	}
	return w.WriteUint32(p.Defense)
}
func (p *ProgressionSyncPacket) Decode(r *Reader) error {
	var err error
	if p.CharID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.Level, err = r.ReadUint16(); err != nil {
		return err
	}
	if p.Exp, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.NextLevelXP, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.CombatPower, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.MaxHP, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.AttackPower, err = r.ReadUint32(); err != nil {
		return err
	}
	p.Defense, err = r.ReadUint32()
	return err
}

type EquipItemRequestPacket struct {
	CharID  uint64
	ItemUID uint64
	Equip   bool
}
func (p *EquipItemRequestPacket) OpCode() OpCode { return OpEquipItemRequest }
func (p *EquipItemRequestPacket) Encode(w *Writer) error {
	if err := w.WriteUint64(p.CharID); err != nil {
		return err
	}
	if err := w.WriteUint64(p.ItemUID); err != nil {
		return err
	}
	return w.WriteBool(p.Equip)
}
func (p *EquipItemRequestPacket) Decode(r *Reader) error {
	var err error
	if p.CharID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.ItemUID, err = r.ReadUint64(); err != nil {
		return err
	}
	p.Equip, err = r.ReadBool()
	return err
}

type EquipItemResponsePacket struct {
	ResultCode  uint32
	CharID      uint64
	ItemUID     uint64
	Equipped    bool
	CombatPower uint32
}
func (p *EquipItemResponsePacket) OpCode() OpCode { return OpEquipItemResponse }
func (p *EquipItemResponsePacket) Encode(w *Writer) error {
	if err := w.WriteUint32(p.ResultCode); err != nil {
		return err
	}
	if err := w.WriteUint64(p.CharID); err != nil {
		return err
	}
	if err := w.WriteUint64(p.ItemUID); err != nil {
		return err
	}
	if err := w.WriteBool(p.Equipped); err != nil {
		return err
	}
	return w.WriteUint32(p.CombatPower)
}
func (p *EquipItemResponsePacket) Decode(r *Reader) error {
	var err error
	if p.ResultCode, err = r.ReadUint32(); err != nil {
		return err
	}
	if p.CharID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.ItemUID, err = r.ReadUint64(); err != nil {
		return err
	}
	if p.Equipped, err = r.ReadBool(); err != nil {
		return err
	}
	p.CombatPower, err = r.ReadUint32()
	return err
}

var (
	readerPool = sync.Pool{New: func() any { return &Reader{} }}
	writerPool = sync.Pool{New: func() any { return NewWriter(256) }}
)

func float32ToBits(f float32) uint32 { return ieee754Float32Bits(f) }
func float32FromBits(bits uint32) float32 { return ieee754Float32FromBits(bits) }
func float64ToBits(f float64) uint64 { return ieee754Float64Bits(f) }
func float64FromBits(bits uint64) float64 { return ieee754Float64FromBits(bits) }

func ieee754Float32Bits(f float32) uint32 {
	if f != f {
		return 0x7FC00000
	}
	var sign uint32
	if f < 0 {
		sign = 0x80000000
		f = -f
	}
	if f > 3.40282346638528859811704183484516925440e+38 {
		return sign | 0x7F800000
	}
	if f == 0 {
		return sign
	}
	exp := 0
	for f >= 2.0 {
		f *= 0.5
		exp++
	}
	for f < 1.0 {
		f *= 2.0
		exp--
	}
	mantissa := uint32((f - 1.0) * (1 << 23))
	biasedExp := uint32(exp + 127)
	return sign | (biasedExp << 23) | (mantissa & 0x7FFFFF)
}

func float64InfVal() float64 {
	// Generuje +Inf w czasie wykonania bez stałego dzielenia przez zero w czasie kompilacji.
	var zero float64
	one := 1.0
	return one / zero
}

func float64NaNVal() float64 {
	// Generuje NaN w czasie wykonania bez stałego dzielenia przez zero w czasie kompilacji.
	var zero float64
	return zero / zero
}

func ieee754Float32FromBits(bits uint32) float32 {
	sign := (bits >> 31) & 1
	exp := int((bits >> 23) & 0xFF)
	mant := bits & 0x7FFFFF
	var val float64
	if exp == 0xFF {
		if mant == 0 {
			val = float64InfVal()
			if sign == 1 {
				return float32(-val)
			}
			return float32(val)
		}
		return float32(float64NaNVal())
	}
	if exp == 0 {
		if mant == 0 {
			if sign == 1 {
				var zero float32
				return -zero
			}
			return 0
		}
		val = float64(mant) * float64Pow2(-149)
	} else {
		val = (1.0 + float64(mant)*float64Pow2(-23)) * float64Pow2(exp-127)
	}
	if sign == 1 {
		val = -val
	}
	return float32(val)
}

func ieee754Float64Bits(f float64) uint64 {
	if f != f {
		return 0x7FF8000000000000
	}
	var sign uint64
	if f < 0 {
		sign = 0x8000000000000000
		f = -f
	}
	if f > 1.797693134862315708145274237317043567981e+308 {
		return sign | 0x7FF0000000000000
	}
	if f == 0 {
		return sign
	}
	exp := 0
	for f >= 2.0 {
		f *= 0.5
		exp++
	}
	for f < 1.0 {
		f *= 2.0
		exp--
	}
	mantissa := uint64((f - 1.0) * float64Pow2(52))
	biasedExp := uint64(exp + 1023)
	return sign | (biasedExp << 52) | (mantissa & 0x000FFFFFFFFFFFFF)
}

func ieee754Float64FromBits(bits uint64) float64 {
	sign := (bits >> 63) & 1
	exp := int((bits >> 52) & 0x7FF)
	mant := bits & 0x000FFFFFFFFFFFFF
	var val float64
	if exp == 0x7FF {
		if mant == 0 {
			val = float64InfVal()
			if sign == 1 {
				return -val
			}
			return val
		}
		return float64NaNVal()
	}
	if exp == 0 {
		if mant == 0 {
			if sign == 1 {
				var zero float64
				return -zero
			}
			return 0
		}
		val = float64(mant) * float64Pow2(-1074)
	} else {
		val = (1.0 + float64(mant)*float64Pow2(-52)) * float64Pow2(exp-1023)
	}
	if sign == 1 {
		val = -val
	}
	return val
}

func float64Pow2(n int) float64 {
	if n == 0 {
		return 1.0
	}
	res := 1.0
	base := 2.0
	exp := n
	if exp < 0 {
		base = 0.5
		exp = -exp
	}
	for exp > 0 {
		if (exp & 1) == 1 {
			res *= base
		}
		base *= base
		exp >>= 1
	}
	return res
}

func NowTimestampMs() uint64 {
	return uint64(time.Now().UnixMilli())
}
"""

SESSION_MANAGER_GO = """package protocol

import (
	"context"
	"errors"
	"fmt"
	"net"
	"sync"
	"sync/atomic"
	"time"
)

type SessionState uint32

const (
	StateConnected SessionState = iota + 1
	StateHandshaking
	StateAuthenticated
	StateInWorld
	StateDisconnecting
	StateClosed
)

func (s SessionState) String() string {
	switch s {
	case StateConnected:
		return "CONNECTED"
	case StateHandshaking:
		return "HANDSHAKING"
	case StateAuthenticated:
		return "AUTHENTICATED"
	case StateInWorld:
		return "IN_WORLD"
	case StateDisconnecting:
		return "DISCONNECTING"
	case StateClosed:
		return "CLOSED"
	default:
		return fmt.Sprintf("UNKNOWN_STATE(%d)", uint32(s))
	}
}

var (
	ErrSessionClosed      = errors.New("session: connection is closed or closing")
	ErrSendQueueFull      = errors.New("session: outbound send queue is full (backpressure)")
	ErrInvalidState       = errors.New("session: operation not permitted in current state")
	ErrAuthRequired       = errors.New("session: opcode requires authenticated session")
	ErrSessionNotFound    = errors.New("session: target session not found")
	ErrDuplicateSessionID = errors.New("session: duplicate session id")
	ErrInvalidTransition  = errors.New("session: invalid session state transition")
)

type SessionConfig struct {
	SendQueueSize     int
	RecvQueueSize     int
	ReadScratchSize   int
	WriteTimeout      time.Duration
	ReadTimeout       time.Duration
	HandshakeTimeout  time.Duration
	HeartbeatInterval time.Duration
	IdleTimeout       time.Duration
	SweepInterval     time.Duration
	MaxSessions       int
}

func DefaultSessionConfig() SessionConfig {
	return SessionConfig{
		SendQueueSize:     256,
		RecvQueueSize:     256,
		ReadScratchSize:   4096,
		WriteTimeout:      5 * time.Second,
		ReadTimeout:       30 * time.Second,
		HandshakeTimeout:  10 * time.Second,
		HeartbeatInterval: 10 * time.Second,
		IdleTimeout:       45 * time.Second,
		SweepInterval:     5 * time.Second,
		MaxSessions:       10000,
	}
}

type DisconnectReason uint32

const (
	DisconnectClientQuit DisconnectReason = iota + 1
	DisconnectTimeout
	DisconnectProtocolError
	DisconnectAuthFailed
	DisconnectKickedByAdmin
	DisconnectServerShutdown
	DisconnectSendQueueOverflow
)

func (r DisconnectReason) String() string {
	switch r {
	case DisconnectClientQuit:
		return "CLIENT_QUIT"
	case DisconnectTimeout:
		return "TIMEOUT"
	case DisconnectProtocolError:
		return "PROTOCOL_ERROR"
	case DisconnectAuthFailed:
		return "AUTH_FAILED"
	case DisconnectKickedByAdmin:
		return "KICKED_BY_ADMIN"
	case DisconnectServerShutdown:
		return "SERVER_SHUTDOWN"
	case DisconnectSendQueueOverflow:
		return "SEND_QUEUE_OVERFLOW"
	default:
		return fmt.Sprintf("REASON_UNKNOWN(%d)", uint32(r))
	}
}

type IncomingMessage struct {
	Session *Session
	Header  Header
	Codec   PacketCodec
}

type ClientIdentity struct {
	AccountID  string
	UserUID    uint64
	CharID     uint64
	EntityID   uint64
	PlatformID uint8
	RegionCode string
}

type SessionStats struct {
	PacketsReceived uint64
	PacketsSent     uint64
	BytesReceived   uint64
	BytesSent       uint64
	DecodeErrors    uint64
	DroppedFrames   uint64
}

type Session struct {
	id         uint64
	conn       net.Conn
	assembler  *StreamAssembler
	registry   *Registry
	cfg        SessionConfig
	onIncoming func(IncomingMessage)
	onClosed   func(*Session, DisconnectReason)

	mu         sync.RWMutex
	state      SessionState
	identity   ClientIdentity
	createdAt  time.Time
	lastSeenAt time.Time
	seqCounter atomic.Uint32

	packetsReceived atomic.Uint64
	packetsSent     atomic.Uint64
	bytesReceived   atomic.Uint64
	bytesSent       atomic.Uint64
	decodeErrors    atomic.Uint64
	droppedFrames   atomic.Uint64

	sendCh    chan []byte
	closeOnce sync.Once
	closeCh   chan struct{}
	ctx       context.Context
	cancel    context.CancelFunc
	wg        sync.WaitGroup
}

func NewSession(
	id uint64,
	conn net.Conn,
	registry *Registry,
	cfg SessionConfig,
	onIncoming func(IncomingMessage),
	onClosed func(*Session, DisconnectReason),
) (*Session, error) {
	if conn == nil {
		return nil, errors.New("session: net.Conn cannot be nil")
	}
	if registry == nil {
		registry = NewRegistry()
	}
	if cfg.SendQueueSize <= 0 {
		cfg.SendQueueSize = DefaultSessionConfig().SendQueueSize
	}
	if cfg.ReadScratchSize <= 0 {
		cfg.ReadScratchSize = DefaultSessionConfig().ReadScratchSize
	}

	now := time.Now()
	ctx, cancel := context.WithCancel(context.Background())

	return &Session{
		id:         id,
		conn:       conn,
		assembler:  NewStreamAssembler(cfg.ReadScratchSize*2, MaxStreamBufferSize),
		registry:   registry,
		cfg:        cfg,
		onIncoming: onIncoming,
		onClosed:   onClosed,
		state:      StateConnected,
		createdAt:  now,
		lastSeenAt: now,
		sendCh:     make(chan []byte, cfg.SendQueueSize),
		closeCh:    make(chan struct{}),
		ctx:        ctx,
		cancel:     cancel,
	}, nil
}

func (s *Session) ID() uint64 { return s.id }

func (s *Session) RemoteAddr() string {
	if s.conn == nil || s.conn.RemoteAddr() == nil {
		return ""
	}
	return s.conn.RemoteAddr().String()
}

func (s *Session) State() SessionState {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.state
}

func (s *Session) Identity() ClientIdentity {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.identity
}

func (s *Session) SetIdentity(fn func(*ClientIdentity)) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if fn != nil {
		fn(&s.identity)
	}
}

func (s *Session) LastSeenAt() time.Time {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.lastSeenAt
}

func (s *Session) Touch() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.lastSeenAt = time.Now()
}

func (s *Session) NextSeqID() uint32 {
	return s.seqCounter.Add(1)
}

func (s *Session) Stats() SessionStats {
	return SessionStats{
		PacketsReceived: s.packetsReceived.Load(),
		PacketsSent:     s.packetsSent.Load(),
		BytesReceived:   s.bytesReceived.Load(),
		BytesSent:       s.bytesSent.Load(),
		DecodeErrors:    s.decodeErrors.Load(),
		DroppedFrames:   s.droppedFrames.Load(),
	}
}

func (s *Session) Transition(next SessionState) error {
	s.mu.Lock()
	defer s.mu.Unlock()

	if s.state == StateClosed {
		return fmt.Errorf("%w: cannot transition from %s to %s", ErrInvalidTransition, s.state, next)
	}
	if s.state == next {
		return nil
	}

	valid := false
	switch s.state {
	case StateConnected:
		valid = next == StateHandshaking || next == StateDisconnecting || next == StateClosed
	case StateHandshaking:
		valid = next == StateAuthenticated || next == StateDisconnecting || next == StateClosed
	case StateAuthenticated:
		valid = next == StateInWorld || next == StateDisconnecting || next == StateClosed
	case StateInWorld:
		valid = next == StateAuthenticated || next == StateDisconnecting || next == StateClosed
	case StateDisconnecting:
		valid = next == StateClosed
	}

	if !valid {
		return fmt.Errorf("%w: %s -> %s", ErrInvalidTransition, s.state, next)
	}

	s.state = next
	return nil
}

func (s *Session) Start() {
	s.wg.Add(3)
	go s.readLoop()
	go s.writeLoop()
	go s.keepaliveLoop()
}

func (s *Session) Close(reason DisconnectReason) {
	s.closeOnce.Do(func() {
		_ = s.Transition(StateDisconnecting)
		s.cancel()
		close(s.closeCh)

		if notifyBytes, err := FramePacket(OpDisconnectNotify, s.NextSeqID(), FlagNone, encodeDisconnectReason(reason)); err == nil {
			select {
			case s.sendCh <- notifyBytes:
			default:
			}
		}

		if s.conn != nil {
			_ = s.conn.Close()
		}

		s.wg.Wait()
		_ = s.Transition(StateClosed)

		if s.onClosed != nil {
			s.onClosed(s, reason)
		}
	})
}

func (s *Session) SendRaw(frame []byte) error {
	if len(frame) == 0 {
		return errors.New("session: cannot send empty frame")
	}
	st := s.State()
	if st == StateDisconnecting || st == StateClosed {
		return ErrSessionClosed
	}
	select {
	case <-s.closeCh:
		return ErrSessionClosed
	case s.sendCh <- frame:
		return nil
	default:
		s.droppedFrames.Add(1)
		return ErrSendQueueFull
	}
}

func (s *Session) SendCodec(codec PacketCodec, flags uint16) error {
	if codec == nil {
		return ErrNilPayload
	}
	frame, err := EncodeCodec(codec, s.NextSeqID(), flags)
	if err != nil {
		return err
	}
	return s.SendRaw(frame)
}

func (s *Session) readLoop() {
	defer s.wg.Done()
	defer s.Close(DisconnectClientQuit)

	scratch := make([]byte, s.cfg.ReadScratchSize)
	for {
		select {
		case <-s.closeCh:
			return
		default:
		}

		if s.cfg.ReadTimeout > 0 && s.conn != nil {
			_ = s.conn.SetReadDeadline(time.Now().Add(s.cfg.ReadTimeout))
		}

		n, err := s.conn.Read(scratch)
		if n > 0 {
			s.Touch()
			s.bytesReceived.Add(uint64(n))

			if appendErr := s.assembler.Append(scratch[:n]); appendErr != nil {
				s.decodeErrors.Add(1)
				s.Close(DisconnectProtocolError)
				return
			}

			packets, drainErr := s.assembler.DrainAll()
			if drainErr != nil {
				s.decodeErrors.Add(1)
				s.Close(DisconnectProtocolError)
				return
			}

			for _, pkt := range packets {
				s.packetsReceived.Add(1)
				if handleErr := s.handlePacket(pkt); handleErr != nil {
					s.decodeErrors.Add(1)
					if errors.Is(handleErr, ErrAuthRequired) || errors.Is(handleErr, ErrInvalidState) {
						s.Close(DisconnectAuthFailed)
						return
					}
					s.Close(DisconnectProtocolError)
					return
				}
			}
		}

		if err != nil {
			if ne, ok := err.(net.Error); ok && ne.Timeout() {
				continue
			}
			return
		}
	}
}

func (s *Session) writeLoop() {
	defer s.wg.Done()
	for {
		select {
		case <-s.closeCh:
			for {
				select {
				case frame := <-s.sendCh:
					s.writeFrameToConn(frame)
				default:
					return
				}
			}
		case frame := <-s.sendCh:
			if !s.writeFrameToConn(frame) {
				go s.Close(DisconnectSendQueueOverflow)
				return
			}
		}
	}
}

func (s *Session) writeFrameToConn(frame []byte) bool {
	if len(frame) == 0 || s.conn == nil {
		return false
	}
	if s.cfg.WriteTimeout > 0 {
		_ = s.conn.SetWriteDeadline(time.Now().Add(s.cfg.WriteTimeout))
	}
	totalWritten := 0
	for totalWritten < len(frame) {
		nw, err := s.conn.Write(frame[totalWritten:])
		if nw > 0 {
			totalWritten += nw
			s.bytesSent.Add(uint64(nw))
		}
		if err != nil {
			return false
		}
	}
	s.packetsSent.Add(1)
	return true
}

func (s *Session) keepaliveLoop() {
	defer s.wg.Done()
	interval := s.cfg.HeartbeatInterval
	if interval <= 0 {
		interval = 10 * time.Second
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()

	for {
		select {
		case <-s.closeCh:
			return
		case <-ticker.C:
			now := time.Now()
			st := s.State()
			lastSeen := s.LastSeenAt()

			if st == StateHandshaking && s.cfg.HandshakeTimeout > 0 {
				if now.Sub(s.createdAt) > s.cfg.HandshakeTimeout {
					go s.Close(DisconnectTimeout)
					return
				}
			}
			if s.cfg.IdleTimeout > 0 && now.Sub(lastSeen) > s.cfg.IdleTimeout {
				go s.Close(DisconnectTimeout)
				return
			}
			_ = s.SendCodec(&PingRequestPacket{
				ClientTimestampMs: uint64(now.UnixMilli()),
			}, FlagHeartbeat)
		}
	}
}

func (s *Session) handlePacket(pkt *Packet) error {
	if pkt == nil {
		return errors.New("session: nil packet")
	}
	schema, ok := s.registry.Get(pkt.Header.OpCode)
	if !ok {
		return fmt.Errorf("%w: %s", ErrUnknownOpCode, pkt.Header.OpCode)
	}
	st := s.State()
	if schema.RequiresAuth && st != StateAuthenticated && st != StateInWorld {
		return fmt.Errorf("%w: opcode %s in state %s", ErrAuthRequired, pkt.Header.OpCode, st)
	}

	switch pkt.Header.OpCode {
	case OpPingRequest:
		codec, err := s.registry.DecodePacket(pkt)
		if err != nil {
			return err
		}
		pingReq := codec.(*PingRequestPacket)
		return s.SendCodec(&PingResponsePacket{
			ClientTimestampMs: pingReq.ClientTimestampMs,
			ServerTimestampMs: NowTimestampMs(),
		}, FlagHeartbeat)
	case OpDisconnectNotify:
		go s.Close(DisconnectClientQuit)
		return nil
	}

	codec, err := s.registry.DecodePacket(pkt)
	if err != nil {
		return err
	}
	if s.onIncoming != nil {
		s.onIncoming(IncomingMessage{
			Session: s,
			Header:  pkt.Header,
			Codec:   codec,
		})
	}
	return nil
}

func encodeDisconnectReason(reason DisconnectReason) []byte {
	w := NewWriter(4)
	_ = w.WriteUint32(uint32(reason))
	return w.Bytes()
}

type SessionManager struct {
	cfg        SessionConfig
	registry   *Registry
	onIncoming func(IncomingMessage)
	onClosed   func(*Session, DisconnectReason)

	mu         sync.RWMutex
	byID       map[uint64]*Session
	byUserUID  map[uint64]*Session
	byEntityID map[uint64]*Session
	nextID     atomic.Uint64

	ctx    context.Context
	cancel context.CancelFunc
	wg     sync.WaitGroup
}

func NewSessionManager(
	cfg SessionConfig,
	registry *Registry,
	onIncoming func(IncomingMessage),
	onClosed func(*Session, DisconnectReason),
) *SessionManager {
	if registry == nil {
		registry = NewRegistry()
	}
	if cfg.MaxSessions <= 0 {
		cfg.MaxSessions = DefaultSessionConfig().MaxSessions
	}
	if cfg.SweepInterval <= 0 {
		cfg.SweepInterval = DefaultSessionConfig().SweepInterval
	}

	ctx, cancel := context.WithCancel(context.Background())
	return &SessionManager{
		cfg:        cfg,
		registry:   registry,
		onIncoming: onIncoming,
		onClosed:   onClosed,
		byID:       make(map[uint64]*Session),
		byUserUID:  make(map[uint64]*Session),
		byEntityID: make(map[uint64]*Session),
		ctx:        ctx,
		cancel:     cancel,
	}
}

func (sm *SessionManager) Start() {
	sm.wg.Add(1)
	go sm.sweepLoop()
}

func (sm *SessionManager) Stop() {
	sm.cancel()
	sm.mu.Lock()
	sessions := make([]*Session, 0, len(sm.byID))
	for _, s := range sm.byID {
		sessions = append(sessions, s)
	}
	sm.mu.Unlock()

	for _, s := range sessions {
		s.Close(DisconnectServerShutdown)
	}
	sm.wg.Wait()
}

func (sm *SessionManager) AcceptConnection(conn net.Conn) (*Session, error) {
	if conn == nil {
		return nil, errors.New("session manager: nil connection")
	}
	sm.mu.Lock()
	if len(sm.byID) >= sm.cfg.MaxSessions {
		sm.mu.Unlock()
		_ = conn.Close()
		return nil, fmt.Errorf("session manager: max sessions limit (%d) reached", sm.cfg.MaxSessions)
	}

	sessionID := sm.nextID.Add(1)
	sess, err := NewSession(
		sessionID,
		conn,
		sm.registry,
		sm.cfg,
		sm.onIncoming,
		func(closedSess *Session, reason DisconnectReason) {
			sm.RemoveSession(closedSess.ID())
			if sm.onClosed != nil {
				sm.onClosed(closedSess, reason)
			}
		},
	)
	if err != nil {
		sm.mu.Unlock()
		return nil, err
	}
	if _, exists := sm.byID[sessionID]; exists {
		sm.mu.Unlock()
		return nil, ErrDuplicateSessionID
	}

	sm.byID[sessionID] = sess
	sm.mu.Unlock()

	_ = sess.Transition(StateHandshaking)
	sess.Start()
	return sess, nil
}

func (sm *SessionManager) BindUserUID(sessionID uint64, userUID uint64, accountID string) error {
	if userUID == 0 {
		return errors.New("session manager: userUID cannot be zero")
	}
	sm.mu.Lock()
	defer sm.mu.Unlock()

	sess, ok := sm.byID[sessionID]
	if !ok {
		return ErrSessionNotFound
	}
	if oldSess, exists := sm.byUserUID[userUID]; exists && oldSess.ID() != sessionID {
		go oldSess.Close(DisconnectKickedByAdmin)
	}
	sess.SetIdentity(func(id *ClientIdentity) {
		id.UserUID = userUID
		id.AccountID = accountID
	})
	sm.byUserUID[userUID] = sess
	return nil
}

func (sm *SessionManager) BindEntityID(sessionID uint64, entityID uint64, charID uint64) error {
	if entityID == 0 {
		return errors.New("session manager: entityID cannot be zero")
	}
	sm.mu.Lock()
	defer sm.mu.Unlock()

	sess, ok := sm.byID[sessionID]
	if !ok {
		return ErrSessionNotFound
	}
	sess.SetIdentity(func(id *ClientIdentity) {
		id.EntityID = entityID
		id.CharID = charID
	})
	sm.byEntityID[entityID] = sess
	return nil
}

func (sm *SessionManager) RemoveSession(sessionID uint64) {
	sm.mu.Lock()
	defer sm.mu.Unlock()

	sess, ok := sm.byID[sessionID]
	if !ok {
		return
	}
	ident := sess.Identity()
	if ident.UserUID != 0 {
		if cur, exists := sm.byUserUID[ident.UserUID]; exists && cur.ID() == sessionID {
			delete(sm.byUserUID, ident.UserUID)
		}
	}
	if ident.EntityID != 0 {
		if cur, exists := sm.byEntityID[ident.EntityID]; exists && cur.ID() == sessionID {
			delete(sm.byEntityID, ident.EntityID)
		}
	}
	delete(sm.byID, sessionID)
}

func (sm *SessionManager) GetByID(sessionID uint64) (*Session, bool) {
	sm.mu.RLock()
	defer sm.mu.RUnlock()
	s, ok := sm.byID[sessionID]
	return s, ok
}

func (sm *SessionManager) GetByUserUID(userUID uint64) (*Session, bool) {
	sm.mu.RLock()
	defer sm.mu.RUnlock()
	s, ok := sm.byUserUID[userUID]
	return s, ok
}

func (sm *SessionManager) GetByEntityID(entityID uint64) (*Session, bool) {
	sm.mu.RLock()
	defer sm.mu.RUnlock()
	s, ok := sm.byEntityID[entityID]
	return s, ok
}

func (sm *SessionManager) Count() int {
	sm.mu.RLock()
	defer sm.mu.RUnlock()
	return len(sm.byID)
}

func (sm *SessionManager) BroadcastCodec(codec PacketCodec, requiredState SessionState, flags uint16) int {
	if codec == nil {
		return 0
	}
	sm.mu.RLock()
	targets := make([]*Session, 0, len(sm.byID))
	for _, s := range sm.byID {
		if requiredState == 0 || s.State() == requiredState {
			targets = append(targets, s)
		}
	}
	sm.mu.RUnlock()

	sentCount := 0
	for _, s := range targets {
		if err := s.SendCodec(codec, flags); err == nil {
			sentCount++
		}
	}
	return sentCount
}

func (sm *SessionManager) sweepLoop() {
	defer sm.wg.Done()
	ticker := time.NewTicker(sm.cfg.SweepInterval)
	defer ticker.Stop()

	for {
		select {
		case <-sm.ctx.Done():
			return
		case <-ticker.C:
			now := time.Now()
			var stale []*Session

			sm.mu.RLock()
			for _, s := range sm.byID {
				st := s.State()
				if st == StateClosed || st == StateDisconnecting {
					stale = append(stale, s)
					continue
				}
				if st == StateHandshaking && sm.cfg.HandshakeTimeout > 0 {
					if now.Sub(s.createdAt) > sm.cfg.HandshakeTimeout {
						stale = append(stale, s)
						continue
					}
				}
				if sm.cfg.IdleTimeout > 0 && now.Sub(s.LastSeenAt()) > sm.cfg.IdleTimeout {
					stale = append(stale, s)
				}
			}
			sm.mu.RUnlock()

			for _, s := range stale {
				s.Close(DisconnectTimeout)
			}
		}
	}
}
"""

AUTH_CHARACTER_SERVICE_GO = """package protocol

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode"
)

const (
	ResultOK                 uint32 = 0
	ResultInvalidCredentials uint32 = 1001
	ResultAccountBanned      uint32 = 1002
	ResultUnsupportedBuild   uint32 = 1003
	ResultTooManyAttempts    uint32 = 1004
	ResultSessionStateError  uint32 = 1005
	ResultMaxSlotsReached    uint32 = 2001
	ResultInvalidCharName    uint32 = 2002
	ResultCharNameTaken      uint32 = 2003
	ResultInvalidClassID     uint32 = 2004
	ResultCharacterNotFound  uint32 = 2005
	ResultCharacterInCombat  uint32 = 2006
	ResultWorldEntryRejected uint32 = 3001
)

const (
	ClassWarrior  uint8 = 1
	ClassWizard   uint8 = 2
	ClassBerserk  uint8 = 3
	ClassAssassin uint8 = 4
	ClassArcher   uint8 = 5
)

const (
	DefaultMaxCharSlots   uint8   = 5
	MinCharacterNameLen   int     = 2
	MaxCharacterNameLen   int     = 16
	DefaultStartZoneID    uint32  = 101
	DefaultStartChannelID uint32  = 1
	DefaultSpawnX         float32 = 0.0
	DefaultSpawnY         float32 = 0.0
	DefaultSpawnZ         float32 = 120.0
	DefaultSpawnYaw       float32 = 0.0
)

var (
	ErrAccountBanned      = errors.New("auth: account is banned")
	ErrInvalidCredentials = errors.New("auth: invalid account credentials")
	ErrInvalidCharName    = errors.New("char: invalid character name")
	ErrCharNameTaken      = errors.New("char: character name is already taken")
	ErrInvalidClassID     = errors.New("char: unsupported character class id")
	ErrMaxCharSlots       = errors.New("char: maximum character slots reached")
	ErrCharacterNotFound  = errors.New("char: character not found or not owned by account")
)

type AccountRecord struct {
	UserUID        uint64    `json:"user_uid"`
	AccountID      string    `json:"account_id"`
	AuthSecret     string    `json:"auth_secret"`
	Banned         bool      `json:"banned"`
	BanReason      string    `json:"ban_reason"`
	FailedAttempts int       `json:"failed_attempts"`
	LockedUntil    time.Time `json:"locked_until"`
	CreatedAt      time.Time `json:"created_at"`
	LastLoginAt    time.Time `json:"last_login_at"`
}

type CharacterRecord struct {
	CharID       uint64    `json:"char_id"`
	UserUID      uint64    `json:"user_uid"`
	Name         string    `json:"name"`
	ClassID      uint8     `json:"class_id"`
	Level        uint16    `json:"level"`
	Exp          uint64    `json:"exp"`
	CombatPower  uint32    `json:"combat_power"`
	LastZoneID   uint32    `json:"last_zone_id"`
	AppearanceID uint32    `json:"appearance_id"`
	PosX         float32   `json:"pos_x"`
	PosY         float32   `json:"pos_y"`
	PosZ         float32   `json:"pos_z"`
	Yaw          float32   `json:"yaw"`
	CreatedAt    time.Time `json:"created_at"`
	LastPlayedAt time.Time `json:"last_played_at"`
}

func (c CharacterRecord) ToSummary() CharacterSummaryPacket {
	return CharacterSummaryPacket{
		CharID:       c.CharID,
		Name:         c.Name,
		ClassID:      c.ClassID,
		Level:        c.Level,
		CombatPower:  c.CombatPower,
		LastZoneID:   c.LastZoneID,
		AppearanceID: c.AppearanceID,
	}
}

type AuthCharacterConfig struct {
	MinSupportedBuild uint32
	MaxSupportedBuild uint32
	MaxCharSlots      uint8
	MaxFailedAttempts int
	LockoutDuration   time.Duration
	TokenSigningKey   []byte
	AllowAutoRegister bool
	DefaultZoneID     uint32
	DefaultChannelID  uint32
}

func DefaultAuthCharacterConfig() AuthCharacterConfig {
	return AuthCharacterConfig{
		MinSupportedBuild: 169000,
		MaxSupportedBuild: 169999,
		MaxCharSlots:      DefaultMaxCharSlots,
		MaxFailedAttempts: 5,
		LockoutDuration:   2 * time.Minute,
		TokenSigningKey:   []byte("dr-v169-private-server-signing-key"),
		AllowAutoRegister: true,
		DefaultZoneID:     DefaultStartZoneID,
		DefaultChannelID:  DefaultStartChannelID,
	}
}

type AuthCharacterStore interface {
	GetOrCreateAccount(accountID, providedToken string, allowAutoRegister bool) (AccountRecord, bool, error)
	UpdateAccountAfterAuth(userUID uint64, success bool, maxAttempts int, lockout time.Duration) error
	ListCharactersByUser(userUID uint64) ([]CharacterRecord, error)
	CreateCharacter(userUID uint64, name string, classID uint8, appearanceID uint32, maxSlots uint8, defaultZone uint32) (CharacterRecord, error)
	GetCharacter(charID uint64, userUID uint64) (CharacterRecord, error)
	DeleteCharacter(charID uint64, userUID uint64) error
	UpdateCharacterSpawn(charID uint64, userUID uint64, zoneID uint32, x, y, z, yaw float32) error
}

type MemoryAuthCharacterStore struct {
	mu            sync.RWMutex
	nextUserUID   atomic.Uint64
	nextCharID    atomic.Uint64
	accountsByID  map[string]*AccountRecord
	accountsByIDx map[uint64]*AccountRecord
	charsByID     map[uint64]*CharacterRecord
	charIDsByUID  map[uint64][]uint64
	nameToCharID  map[string]uint64
}

func NewMemoryAuthCharacterStore() *MemoryAuthCharacterStore {
	store := &MemoryAuthCharacterStore{
		accountsByID:  make(map[string]*AccountRecord),
		accountsByIDx: make(map[uint64]*AccountRecord),
		charsByID:     make(map[uint64]*CharacterRecord),
		charIDsByUID:  make(map[uint64][]uint64),
		nameToCharID:  make(map[string]uint64),
	}
	store.nextUserUID.Store(100000)
	store.nextCharID.Store(500000)
	return store
}

func (s *MemoryAuthCharacterStore) SeedAccount(accountID, authSecret string, banned bool, banReason string) AccountRecord {
	s.mu.Lock()
	defer s.mu.Unlock()

	normID := strings.TrimSpace(accountID)
	if existing, ok := s.accountsByID[normID]; ok {
		existing.AuthSecret = authSecret
		existing.Banned = banned
		existing.BanReason = banReason
		return *existing
	}

	uid := s.nextUserUID.Add(1)
	now := time.Now()
	rec := &AccountRecord{
		UserUID:     uid,
		AccountID:   normID,
		AuthSecret:  authSecret,
		Banned:      banned,
		BanReason:   banReason,
		CreatedAt:   now,
		LastLoginAt: now,
	}
	s.accountsByID[normID] = rec
	s.accountsByIDx[uid] = rec
	return *rec
}

func (s *MemoryAuthCharacterStore) GetOrCreateAccount(accountID, providedToken string, allowAutoRegister bool) (AccountRecord, bool, error) {
	normID := strings.TrimSpace(accountID)
	if normID == "" {
		return AccountRecord{}, false, ErrInvalidCredentials
	}

	s.mu.Lock()
	defer s.mu.Unlock()

	if acc, ok := s.accountsByID[normID]; ok {
		return *acc, false, nil
	}
	if !allowAutoRegister {
		return AccountRecord{}, false, ErrInvalidCredentials
	}

	uid := s.nextUserUID.Add(1)
	now := time.Now()
	rec := &AccountRecord{
		UserUID:     uid,
		AccountID:   normID,
		AuthSecret:  providedToken,
		CreatedAt:   now,
		LastLoginAt: now,
	}
	s.accountsByID[normID] = rec
	s.accountsByIDx[uid] = rec
	return *rec, true, nil
}

func (s *MemoryAuthCharacterStore) UpdateAccountAfterAuth(userUID uint64, success bool, maxAttempts int, lockout time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()

	acc, ok := s.accountsByIDx[userUID]
	if !ok {
		return ErrInvalidCredentials
	}

	now := time.Now()
	if success {
		acc.FailedAttempts = 0
		acc.LockedUntil = time.Time{}
		acc.LastLoginAt = now
		return nil
	}

	acc.FailedAttempts++
	if maxAttempts > 0 && acc.FailedAttempts >= maxAttempts && lockout > 0 {
		acc.LockedUntil = now.Add(lockout)
	}
	return nil
}

func (s *MemoryAuthCharacterStore) ListCharactersByUser(userUID uint64) ([]CharacterRecord, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()

	ids := s.charIDsByUID[userUID]
	out := make([]CharacterRecord, 0, len(ids))
	for _, cid := range ids {
		if ch, ok := s.charsByID[cid]; ok {
			out = append(out, *ch)
		}
	}
	return out, nil
}

func (s *MemoryAuthCharacterStore) CreateCharacter(
	userUID uint64,
	name string,
	classID uint8,
	appearanceID uint32,
	maxSlots uint8,
	defaultZone uint32,
) (CharacterRecord, error) {
	s.mu.Lock()
	defer s.mu.Unlock()

	existingIDs := s.charIDsByUID[userUID]
	if maxSlots > 0 && len(existingIDs) >= int(maxSlots) {
		return CharacterRecord{}, ErrMaxCharSlots
	}

	lowerName := strings.ToLower(name)
	if _, exists := s.nameToCharID[lowerName]; exists {
		return CharacterRecord{}, ErrCharNameTaken
	}

	charID := s.nextCharID.Add(1)
	now := time.Now()
	rec := &CharacterRecord{
		CharID:       charID,
		UserUID:      userUID,
		Name:         name,
		ClassID:      classID,
		Level:        1,
		Exp:          0,
		CombatPower:  baseCombatPowerForClass(classID),
		LastZoneID:   defaultZone,
		AppearanceID: appearanceID,
		PosX:         DefaultSpawnX,
		PosY:         DefaultSpawnY,
		PosZ:         DefaultSpawnZ,
		Yaw:          DefaultSpawnYaw,
		CreatedAt:    now,
		LastPlayedAt: now,
	}

	s.charsByID[charID] = rec
	s.charIDsByUID[userUID] = append(s.charIDsByUID[userUID], charID)
	s.nameToCharID[lowerName] = charID
	return *rec, nil
}

func (s *MemoryAuthCharacterStore) GetCharacter(charID uint64, userUID uint64) (CharacterRecord, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()

	ch, ok := s.charsByID[charID]
	if !ok || ch.UserUID != userUID {
		return CharacterRecord{}, ErrCharacterNotFound
	}
	return *ch, nil
}

func (s *MemoryAuthCharacterStore) DeleteCharacter(charID uint64, userUID uint64) error {
	s.mu.Lock()
	defer s.mu.Unlock()

	ch, ok := s.charsByID[charID]
	if !ok || ch.UserUID != userUID {
		return ErrCharacterNotFound
	}

	delete(s.nameToCharID, strings.ToLower(ch.Name))
	delete(s.charsByID, charID)

	ids := s.charIDsByUID[userUID]
	filtered := ids[:0]
	for _, id := range ids {
		if id != charID {
			filtered = append(filtered, id)
		}
	}
	s.charIDsByUID[userUID] = filtered
	return nil
}

func (s *MemoryAuthCharacterStore) UpdateCharacterSpawn(charID uint64, userUID uint64, zoneID uint32, x, y, z, yaw float32) error {
	s.mu.Lock()
	defer s.mu.Unlock()

	ch, ok := s.charsByID[charID]
	if !ok || ch.UserUID != userUID {
		return ErrCharacterNotFound
	}

	ch.LastZoneID = zoneID
	ch.PosX = x
	ch.PosY = y
	ch.PosZ = z
	ch.Yaw = yaw
	ch.LastPlayedAt = time.Now()
	return nil
}

type AuthCharacterService struct {
	cfg            AuthCharacterConfig
	store          AuthCharacterStore
	sessionManager *SessionManager
	entitySeq      atomic.Uint64
}

func NewAuthCharacterService(
	cfg AuthCharacterConfig,
	store AuthCharacterStore,
	sessionManager *SessionManager,
) *AuthCharacterService {
	if cfg.MaxCharSlots == 0 {
		cfg.MaxCharSlots = DefaultMaxCharSlots
	}
	if cfg.DefaultZoneID == 0 {
		cfg.DefaultZoneID = DefaultStartZoneID
	}
	if cfg.DefaultChannelID == 0 {
		cfg.DefaultChannelID = DefaultStartChannelID
	}
	if len(cfg.TokenSigningKey) == 0 {
		cfg.TokenSigningKey = DefaultAuthCharacterConfig().TokenSigningKey
	}
	if store == nil {
		store = NewMemoryAuthCharacterStore()
	}

	svc := &AuthCharacterService{
		cfg:            cfg,
		store:          store,
		sessionManager: sessionManager,
	}
	svc.entitySeq.Store(9000000)
	return svc
}

func (svc *AuthCharacterService) HandleMessage(msg IncomingMessage) bool {
	if msg.Session == nil || msg.Codec == nil {
		return false
	}

	switch codec := msg.Codec.(type) {
	case *HandshakeRequestPacket:
		svc.handleHandshake(msg.Session, codec)
		return true
	case *AuthLoginRequestPacket:
		svc.handleAuthLogin(msg.Session, codec)
		return true
	case *CharListRequestPacket:
		svc.handleCharList(msg.Session)
		return true
	case *CharCreateRequestPacket:
		svc.handleCharCreate(msg.Session, codec)
		return true
	case *CharSelectRequestPacket:
		svc.handleCharSelect(msg.Session, codec)
		return true
	case *CharDeleteRequestPacket:
		svc.handleCharDelete(msg.Session, codec)
		return true
	case *EnterWorldRequestPacket:
		svc.handleEnterWorld(msg.Session, codec)
		return true
	default:
		return false
	}
}

func (svc *AuthCharacterService) handleHandshake(sess *Session, req *HandshakeRequestPacket) {
	if svc.cfg.MinSupportedBuild > 0 && req.ClientBuild < svc.cfg.MinSupportedBuild {
		_ = sess.SendCodec(&HandshakeAcceptPacket{
			SessionID:      0,
			ServerEpochSec: uint64(time.Now().Unix()),
			ServerBuildTag: "ERR_BUILD_TOO_OLD",
		}, FlagNone)
		go sess.Close(DisconnectProtocolError)
		return
	}
	if svc.cfg.MaxSupportedBuild > 0 && req.ClientBuild > svc.cfg.MaxSupportedBuild {
		_ = sess.SendCodec(&HandshakeAcceptPacket{
			SessionID:      0,
			ServerEpochSec: uint64(time.Now().Unix()),
			ServerBuildTag: "ERR_BUILD_TOO_NEW",
		}, FlagNone)
		go sess.Close(DisconnectProtocolError)
		return
	}

	sess.SetIdentity(func(id *ClientIdentity) {
		id.PlatformID = req.PlatformID
		id.RegionCode = req.RegionCode
	})
	if sess.State() == StateConnected {
		_ = sess.Transition(StateHandshaking)
	}
	_ = sess.SendCodec(&HandshakeAcceptPacket{
		SessionID:         sess.ID(),
		ServerEpochSec:    uint64(time.Now().Unix()),
		EncryptionEnabled: false,
		ServerBuildTag:    "DR_1.69.0_PRIVATE_CORE",
	}, FlagNone)
}

func (svc *AuthCharacterService) handleAuthLogin(sess *Session, req *AuthLoginRequestPacket) {
	st := sess.State()
	if st != StateConnected && st != StateHandshaking {
		_ = sess.SendCodec(&AuthLoginResponsePacket{ResultCode: ResultSessionStateError}, FlagNone)
		return
	}

	acc, isNew, err := svc.store.GetOrCreateAccount(req.AccountID, req.AuthToken, svc.cfg.AllowAutoRegister)
	if err != nil {
		_ = sess.SendCodec(&AuthLoginResponsePacket{ResultCode: ResultInvalidCredentials}, FlagNone)
		go sess.Close(DisconnectAuthFailed)
		return
	}
	if acc.Banned {
		_ = sess.SendCodec(&AuthLoginResponsePacket{ResultCode: ResultAccountBanned, UserUID: acc.UserUID}, FlagNone)
		go sess.Close(DisconnectAuthFailed)
		return
	}

	now := time.Now()
	if !acc.LockedUntil.IsZero() && now.Before(acc.LockedUntil) {
		_ = sess.SendCodec(&AuthLoginResponsePacket{ResultCode: ResultTooManyAttempts, UserUID: acc.UserUID}, FlagNone)
		return
	}
	if !isNew && acc.AuthSecret != "" && req.AuthToken != acc.AuthSecret {
		_ = svc.store.UpdateAccountAfterAuth(acc.UserUID, false, svc.cfg.MaxFailedAttempts, svc.cfg.LockoutDuration)
		_ = sess.SendCodec(&AuthLoginResponsePacket{ResultCode: ResultInvalidCredentials}, FlagNone)
		return
	}

	_ = svc.store.UpdateAccountAfterAuth(acc.UserUID, true, svc.cfg.MaxFailedAttempts, svc.cfg.LockoutDuration)
	if sess.State() == StateConnected {
		_ = sess.Transition(StateHandshaking)
	}
	if err := sess.Transition(StateAuthenticated); err != nil {
		_ = sess.SendCodec(&AuthLoginResponsePacket{ResultCode: ResultSessionStateError}, FlagNone)
		return
	}
	if svc.sessionManager != nil {
		_ = svc.sessionManager.BindUserUID(sess.ID(), acc.UserUID, acc.AccountID)
	}

	token := svc.issueWorldToken(sess.ID(), acc.UserUID, now.Add(24*time.Hour))
	_ = sess.SendCodec(&AuthLoginResponsePacket{
		ResultCode: ResultOK,
		UserUID:    acc.UserUID,
		WorldToken: token,
	}, FlagNone)
}

func (svc *AuthCharacterService) handleCharList(sess *Session) {
	ident := sess.Identity()
	if ident.UserUID == 0 {
		_ = sess.SendCodec(&CharListResponsePacket{ResultCode: ResultSessionStateError, MaxSlots: svc.cfg.MaxCharSlots}, FlagNone)
		return
	}
	chars, err := svc.store.ListCharactersByUser(ident.UserUID)
	if err != nil {
		_ = sess.SendCodec(&CharListResponsePacket{ResultCode: ResultCharacterNotFound, MaxSlots: svc.cfg.MaxCharSlots}, FlagNone)
		return
	}
	summaries := make([]CharacterSummaryPacket, 0, len(chars))
	for _, ch := range chars {
		summaries = append(summaries, ch.ToSummary())
	}
	_ = sess.SendCodec(&CharListResponsePacket{
		ResultCode: ResultOK,
		MaxSlots:   svc.cfg.MaxCharSlots,
		Characters: summaries,
	}, FlagNone)
}

func (svc *AuthCharacterService) handleCharCreate(sess *Session, req *CharCreateRequestPacket) {
	ident := sess.Identity()
	if ident.UserUID == 0 {
		_ = sess.SendCodec(&CharCreateResponsePacket{ResultCode: ResultSessionStateError}, FlagNone)
		return
	}
	if !isValidClassID(req.ClassID) {
		_ = sess.SendCodec(&CharCreateResponsePacket{ResultCode: ResultInvalidClassID}, FlagNone)
		return
	}
	cleanName := strings.TrimSpace(req.Name)
	if !isValidCharacterName(cleanName) {
		_ = sess.SendCodec(&CharCreateResponsePacket{ResultCode: ResultInvalidCharName}, FlagNone)
		return
	}
	rec, err := svc.store.CreateCharacter(ident.UserUID, cleanName, req.ClassID, req.AppearanceID, svc.cfg.MaxCharSlots, svc.cfg.DefaultZoneID)
	if err != nil {
		code := ResultCharacterNotFound
		switch {
		case errors.Is(err, ErrMaxCharSlots):
			code = ResultMaxSlotsReached
		case errors.Is(err, ErrCharNameTaken):
			code = ResultCharNameTaken
		case errors.Is(err, ErrInvalidCharName):
			code = ResultInvalidCharName
		case errors.Is(err, ErrInvalidClassID):
			code = ResultInvalidClassID
		}
		_ = sess.SendCodec(&CharCreateResponsePacket{ResultCode: code}, FlagNone)
		return
	}
	_ = sess.SendCodec(&CharCreateResponsePacket{
		ResultCode: ResultOK,
		Character:  rec.ToSummary(),
	}, FlagNone)
}

func (svc *AuthCharacterService) handleCharSelect(sess *Session, req *CharSelectRequestPacket) {
	ident := sess.Identity()
	if ident.UserUID == 0 {
		_ = sess.SendCodec(&CharSelectResponsePacket{ResultCode: ResultSessionStateError, CharID: req.CharID}, FlagNone)
		return
	}
	ch, err := svc.store.GetCharacter(req.CharID, ident.UserUID)
	if err != nil {
		_ = sess.SendCodec(&CharSelectResponsePacket{ResultCode: ResultCharacterNotFound, CharID: req.CharID}, FlagNone)
		return
	}

	entityID := svc.entitySeq.Add(1)
	zoneID := ch.LastZoneID
	if zoneID == 0 {
		zoneID = svc.cfg.DefaultZoneID
	}

	sess.SetIdentity(func(id *ClientIdentity) {
		id.CharID = ch.CharID
		id.EntityID = entityID
	})
	if svc.sessionManager != nil {
		_ = svc.sessionManager.BindEntityID(sess.ID(), entityID, ch.CharID)
	}
	_ = sess.SendCodec(&CharSelectResponsePacket{
		ResultCode: ResultOK,
		CharID:     ch.CharID,
		EntityID:   entityID,
		ZoneID:     zoneID,
		ChannelID:  svc.cfg.DefaultChannelID,
	}, FlagNone)
}

func (svc *AuthCharacterService) handleCharDelete(sess *Session, req *CharDeleteRequestPacket) {
	ident := sess.Identity()
	if ident.UserUID == 0 {
		_ = sess.SendCodec(&CharDeleteResponsePacket{ResultCode: ResultSessionStateError, CharID: req.CharID}, FlagNone)
		return
	}
	if ident.CharID != 0 && ident.CharID == req.CharID {
		_ = sess.SendCodec(&CharDeleteResponsePacket{ResultCode: ResultCharacterInCombat, CharID: req.CharID}, FlagNone)
		return
	}
	if err := svc.store.DeleteCharacter(req.CharID, ident.UserUID); err != nil {
		_ = sess.SendCodec(&CharDeleteResponsePacket{ResultCode: ResultCharacterNotFound, CharID: req.CharID}, FlagNone)
		return
	}
	_ = sess.SendCodec(&CharDeleteResponsePacket{ResultCode: ResultOK, CharID: req.CharID}, FlagNone)
}

func (svc *AuthCharacterService) handleEnterWorld(sess *Session, req *EnterWorldRequestPacket) {
	ident := sess.Identity()
	if ident.UserUID == 0 {
		_ = sess.SendCodec(&EnterWorldResponsePacket{ResultCode: ResultSessionStateError, CharID: req.CharID, EntityID: req.EntityID}, FlagNone)
		return
	}
	ch, err := svc.store.GetCharacter(req.CharID, ident.UserUID)
	if err != nil {
		_ = sess.SendCodec(&EnterWorldResponsePacket{ResultCode: ResultCharacterNotFound, CharID: req.CharID, EntityID: req.EntityID}, FlagNone)
		return
	}

	entityID := ident.EntityID
	if entityID == 0 {
		entityID = req.EntityID
		if entityID == 0 {
			entityID = svc.entitySeq.Add(1)
		}
	}
	zoneID := ch.LastZoneID
	if zoneID == 0 {
		zoneID = svc.cfg.DefaultZoneID
	}

	spawnX, spawnY, spawnZ, spawnYaw := ch.PosX, ch.PosY, ch.PosZ, ch.Yaw
	if spawnZ == 0 && spawnX == 0 && spawnY == 0 {
		spawnX, spawnY, spawnZ, spawnYaw = DefaultSpawnX, DefaultSpawnY, DefaultSpawnZ, DefaultSpawnYaw
	}

	_ = svc.store.UpdateCharacterSpawn(ch.CharID, ident.UserUID, zoneID, spawnX, spawnY, spawnZ, spawnYaw)
	sess.SetIdentity(func(id *ClientIdentity) {
		id.CharID = ch.CharID
		id.EntityID = entityID
	})
	if svc.sessionManager != nil {
		_ = svc.sessionManager.BindEntityID(sess.ID(), entityID, ch.CharID)
	}
	if sess.State() == StateAuthenticated {
		_ = sess.Transition(StateInWorld)
	}
	_ = sess.SendCodec(&EnterWorldResponsePacket{
		ResultCode: ResultOK,
		CharID:     ch.CharID,
		EntityID:   entityID,
		ZoneID:     zoneID,
		SpawnX:     spawnX,
		SpawnY:     spawnY,
		SpawnZ:     spawnZ,
		SpawnYaw:   spawnYaw,
	}, FlagNone)
}

func (svc *AuthCharacterService) issueWorldToken(sessionID uint64, userUID uint64, expiresAt time.Time) string {
	payload := fmt.Sprintf("%d:%d:%d", sessionID, userUID, expiresAt.Unix())
	mac := hmac.New(sha256.New, svc.cfg.TokenSigningKey)
	_, _ = mac.Write([]byte(payload))
	sig := hex.EncodeToString(mac.Sum(nil))
	return payload + ":" + sig
}

func isValidClassID(classID uint8) bool {
	switch classID {
	case ClassWarrior, ClassWizard, ClassBerserk, ClassAssassin, ClassArcher:
		return true
	default:
		return false
	}
}

func baseCombatPowerForClass(classID uint8) uint32 {
	switch classID {
	case ClassWarrior:
		return 1450
	case ClassWizard:
		return 1380
	case ClassBerserk:
		return 1520
	case ClassAssassin:
		return 1420
	case ClassArcher:
		return 1400
	default:
		return 1200
	}
}

func isValidCharacterName(name string) bool {
	runes := []rune(name)
	if len(runes) < MinCharacterNameLen || len(runes) > MaxCharacterNameLen {
		return false
	}
	for _, r := range runes {
		if unicode.IsLetter(r) || unicode.IsDigit(r) || r == '_' {
			continue
		}
		return false
	}
	return true
}
"""

WORLD_COMBAT_SERVICE_GO = """package protocol

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"sync/atomic"
	"time"
)

const (
	EntityTypePlayer  uint8 = 1
	EntityTypeMonster uint8 = 2
)

const (
	DespawnReasonLeave   uint8 = 1
	DespawnReasonDespawn uint8 = 2
)

var (
	ErrEntityNotFound   = errors.New("world: entity not found in zone")
	ErrEntityDead       = errors.New("world: entity is dead")
	ErrInvalidTarget    = errors.New("world: invalid combat target")
	ErrSkillOnCooldown  = errors.New("combat: skill is still on cooldown")
	ErrTargetOutOfRange = errors.New("combat: target is outside skill range")
	ErrMovementTooFast  = errors.New("movement: displacement exceeds allowed speed")
	ErrOutOfZoneBounds  = errors.New("movement: coordinates outside zone boundaries")
	ErrUnknownSkill     = errors.New("combat: unknown skill id")
)

type ZoneChannelKey struct {
	ZoneID    uint32
	ChannelID uint32
}

type SkillDefinition struct {
	SkillID        uint32
	Name           string
	Cooldown       time.Duration
	MaxRange       float32
	DamageMult     float64
	FlatBonus      uint32
	CritChancePct  float64
	CritMultiplier float64
	ExpReward      uint64
}

type WorldEntity struct {
	EntityID       uint64
	CharID         uint64
	UserUID        uint64
	SessionID      uint64
	Name           string
	EntityType     uint8
	ClassOrMobID   uint32
	Level          uint16
	HP             uint32
	MaxHP          uint32
	AttackPower    uint32
	Defense        uint32
	MoveSpeed      float32
	PosX           float32
	PosY           float32
	PosZ           float32
	Yaw            float32
	Alive          bool
	DiedAt         time.Time
	RespawnAt      time.Time
	SpawnX         float32
	SpawnY         float32
	SpawnZ         float32
	SpawnYaw       float32
	LastMoveAt     time.Time
	SkillCooldowns map[uint32]time.Time
	Exp            uint64
}

type WorldConfig struct {
	TickInterval        time.Duration
	MaxMoveSpeedUE      float32
	SpeedToleranceMult  float32
	ZoneHalfExtentXY    float32
	MinZ                float32
	MaxZ                float32
	MonsterRespawnDelay time.Duration
	DefaultZoneID       uint32
	DefaultChannelID    uint32
}

func DefaultWorldConfig() WorldConfig {
	return WorldConfig{
		TickInterval:        100 * time.Millisecond,
		MaxMoveSpeedUE:      720.0,
		SpeedToleranceMult:  1.35,
		ZoneHalfExtentXY:    12000.0,
		MinZ:                -2000.0,
		MaxZ:                5000.0,
		MonsterRespawnDelay: 8 * time.Second,
		DefaultZoneID:       DefaultStartZoneID,
		DefaultChannelID:    DefaultStartChannelID,
	}
}

type ZoneInstance struct {
	mu       sync.RWMutex
	key      ZoneChannelKey
	entities map[uint64]*WorldEntity
}

func NewZoneInstance(key ZoneChannelKey) *ZoneInstance {
	return &ZoneInstance{key: key, entities: make(map[uint64]*WorldEntity)}
}

type WorldCombatService struct {
	cfg            WorldConfig
	sessionManager *SessionManager
	store          AuthCharacterStore

	mu          sync.RWMutex
	zones       map[ZoneChannelKey]*ZoneInstance
	entityToKey map[uint64]ZoneChannelKey
	skills      map[uint32]SkillDefinition
	mobIDSeq    atomic.Uint64
	serverTick  atomic.Uint32

	ctx    context.Context
	cancel context.CancelFunc
	wg     sync.WaitGroup
}

func NewWorldCombatService(
	cfg WorldConfig,
	sessionManager *SessionManager,
	store AuthCharacterStore,
) *WorldCombatService {
	if cfg.TickInterval <= 0 {
		cfg.TickInterval = DefaultWorldConfig().TickInterval
	}
	if cfg.MaxMoveSpeedUE <= 0 {
		cfg.MaxMoveSpeedUE = DefaultWorldConfig().MaxMoveSpeedUE
	}
	if cfg.SpeedToleranceMult <= 0 {
		cfg.SpeedToleranceMult = DefaultWorldConfig().SpeedToleranceMult
	}
	if cfg.ZoneHalfExtentXY <= 0 {
		cfg.ZoneHalfExtentXY = DefaultWorldConfig().ZoneHalfExtentXY
	}
	if cfg.MonsterRespawnDelay <= 0 {
		cfg.MonsterRespawnDelay = DefaultWorldConfig().MonsterRespawnDelay
	}
	if cfg.DefaultZoneID == 0 {
		cfg.DefaultZoneID = DefaultStartZoneID
	}
	if cfg.DefaultChannelID == 0 {
		cfg.DefaultChannelID = DefaultStartChannelID
	}

	ctx, cancel := context.WithCancel(context.Background())
	svc := &WorldCombatService{
		cfg:            cfg,
		sessionManager: sessionManager,
		store:          store,
		zones:          make(map[ZoneChannelKey]*ZoneInstance),
		entityToKey:    make(map[uint64]ZoneChannelKey),
		skills:         make(map[uint32]SkillDefinition),
		ctx:            ctx,
		cancel:         cancel,
	}
	svc.mobIDSeq.Store(50000000)
	svc.registerDefaultSkills()
	svc.seedDefaultMonsters()
	return svc
}

func (svc *WorldCombatService) Start() {
	svc.wg.Add(1)
	go svc.worldLoop()
}

func (svc *WorldCombatService) Stop() {
	svc.cancel()
	svc.wg.Wait()
}

func (svc *WorldCombatService) registerDefaultSkills() {
	svc.skills[1] = SkillDefinition{1, "BasicSlash", 350 * time.Millisecond, 320.0, 1.0, 15, 12.0, 1.65, 25}
	svc.skills[101] = SkillDefinition{101, "ShadowCleave", 1500 * time.Millisecond, 420.0, 1.65, 45, 20.0, 1.85, 55}
	svc.skills[102] = SkillDefinition{102, "AbyssalLance", 2500 * time.Millisecond, 850.0, 2.15, 80, 25.0, 2.0, 90}
}

func (svc *WorldCombatService) seedDefaultMonsters() {
	key := ZoneChannelKey{ZoneID: svc.cfg.DefaultZoneID, ChannelID: svc.cfg.DefaultChannelID}
	mobs := []struct {
		mobID uint32
		name  string
		lvl   uint16
		maxHP uint32
		atk   uint32
		def   uint32
		x, y  float32
		z, yaw float32
	}{
		{2001, "ShadowGolem", 5, 1200, 95, 25, 450.0, 220.0, 120.0, 180.0},
		{2002, "CrimsonReaper", 8, 2200, 140, 40, -520.0, 380.0, 120.0, 45.0},
		{2003, "AbyssalWarden", 12, 4800, 210, 75, 0.0, 950.0, 120.0, 270.0},
	}

	for _, m := range mobs {
		eid := svc.mobIDSeq.Add(1)
		ent := &WorldEntity{
			EntityID:       eid,
			Name:           m.name,
			EntityType:     EntityTypeMonster,
			ClassOrMobID:   m.mobID,
			Level:          m.lvl,
			HP:             m.maxHP,
			MaxHP:          m.maxHP,
			AttackPower:    m.atk,
			Defense:        m.def,
			MoveSpeed:      350.0,
			PosX:           m.x,
			PosY:           m.y,
			PosZ:           m.z,
			Yaw:            m.yaw,
			Alive:          true,
			SpawnX:         m.x,
			SpawnY:         m.y,
			SpawnZ:         m.z,
			SpawnYaw:       m.yaw,
			LastMoveAt:     time.Now(),
			SkillCooldowns: make(map[uint32]time.Time),
		}
		_ = svc.SpawnEntity(key, ent, 0)
	}
}

func (svc *WorldCombatService) RegisterSkill(def SkillDefinition) {
	svc.mu.Lock()
	svc.skills[def.SkillID] = def
	svc.mu.Unlock()
}

func (svc *WorldCombatService) ApplyProgressionBonuses(entityID uint64, level uint16, exp uint64, maxHP uint32, atk uint32, def uint32) {
	if entityID == 0 {
		return
	}
	svc.mu.RLock()
	key, ok := svc.entityToKey[entityID]
	svc.mu.RUnlock()
	if !ok {
		return
	}
	zone := svc.GetOrCreateZone(key)
	zone.mu.Lock()
	defer zone.mu.Unlock()

	ent, exists := zone.entities[entityID]
	if !exists || !ent.Alive {
		return
	}
	ent.Level = level
	ent.Exp = exp
	if maxHP > 0 {
		ent.MaxHP = maxHP
		if ent.HP > ent.MaxHP || ent.HP == 0 {
			ent.HP = ent.MaxHP
		}
	}
	if atk > 0 {
		ent.AttackPower = atk
	}
	if def > 0 {
		ent.Defense = def
	}
}

func (svc *WorldCombatService) GetOrCreateZone(key ZoneChannelKey) *ZoneInstance {
	if key.ZoneID == 0 {
		key.ZoneID = svc.cfg.DefaultZoneID
	}
	if key.ChannelID == 0 {
		key.ChannelID = svc.cfg.DefaultChannelID
	}
	svc.mu.Lock()
	defer svc.mu.Unlock()

	if z, ok := svc.zones[key]; ok {
		return z
	}
	z := NewZoneInstance(key)
	svc.zones[key] = z
	return z
}

func (svc *WorldCombatService) SpawnEntity(key ZoneChannelKey, ent *WorldEntity, excludeSessionID uint64) error {
	if ent == nil || ent.EntityID == 0 {
		return errors.New("world: invalid entity or zero EntityID")
	}
	zone := svc.GetOrCreateZone(key)
	now := time.Now()
	if ent.LastMoveAt.IsZero() {
		ent.LastMoveAt = now
	}
	if ent.SkillCooldowns == nil {
		ent.SkillCooldowns = make(map[uint32]time.Time)
	}
	if ent.MaxHP == 0 {
		ent.MaxHP = 1000
	}
	if ent.HP == 0 && ent.Alive {
		ent.HP = ent.MaxHP
	}

	svc.mu.Lock()
	if oldKey, exists := svc.entityToKey[ent.EntityID]; exists && oldKey != key {
		delete(svc.entityToKey, ent.EntityID)
	}
	svc.entityToKey[ent.EntityID] = key
	svc.mu.Unlock()

	zone.mu.Lock()
	zone.entities[ent.EntityID] = ent
	var existingSpawns []*EntitySpawnNotifyPacket
	for id, other := range zone.entities {
		if id == ent.EntityID || !other.Alive {
			continue
		}
		existingSpawns = append(existingSpawns, entityToSpawnPacket(other))
	}
	zone.mu.Unlock()

	if ent.EntityType == EntityTypePlayer && svc.sessionManager != nil && ent.SessionID != 0 {
		if sess, ok := svc.sessionManager.GetByID(ent.SessionID); ok {
			for _, pkt := range existingSpawns {
				_ = sess.SendCodec(pkt, FlagNone)
			}
		}
	}

	svc.broadcastToZone(key, entityToSpawnPacket(ent), excludeSessionID)
	return nil
}

func (svc *WorldCombatService) DespawnEntity(entityID uint64, reason uint8) error {
	svc.mu.Lock()
	key, ok := svc.entityToKey[entityID]
	if ok {
		delete(svc.entityToKey, entityID)
	}
	svc.mu.Unlock()
	if !ok {
		return ErrEntityNotFound
	}

	zone := svc.GetOrCreateZone(key)
	zone.mu.Lock()
	ent, exists := zone.entities[entityID]
	if exists {
		delete(zone.entities, entityID)
	}
	zone.mu.Unlock()
	if !exists {
		return ErrEntityNotFound
	}

	var excludeSess uint64
	if ent.EntityType == EntityTypePlayer {
		excludeSess = ent.SessionID
	}
	svc.broadcastToZone(key, &EntityDespawnNotifyPacket{EntityID: entityID, Reason: reason}, excludeSess)
	return nil
}

func (svc *WorldCombatService) OnSessionEnterWorld(sess *Session, resp *EnterWorldResponsePacket) {
	if sess == nil || resp == nil || resp.ResultCode != ResultOK {
		return
	}
	ident := sess.Identity()
	maxHP, atk, def, moveSpeed := statsForClassID(uint8((resp.CharID % 5) + 1))
	if svc.store != nil && ident.UserUID != 0 {
		if ch, err := svc.store.GetCharacter(resp.CharID, ident.UserUID); err == nil {
			maxHP, atk, def, moveSpeed = statsForClassID(ch.ClassID)
		}
	}

	key := ZoneChannelKey{ZoneID: resp.ZoneID, ChannelID: svc.cfg.DefaultChannelID}
	ent := &WorldEntity{
		EntityID:       resp.EntityID,
		CharID:         resp.CharID,
		UserUID:        ident.UserUID,
		SessionID:      sess.ID(),
		Name:           ident.AccountID,
		EntityType:     EntityTypePlayer,
		ClassOrMobID:   uint32(resp.CharID),
		Level:          1,
		HP:             maxHP,
		MaxHP:          maxHP,
		AttackPower:    atk,
		Defense:        def,
		MoveSpeed:      moveSpeed,
		PosX:           resp.SpawnX,
		PosY:           resp.SpawnY,
		PosZ:           resp.SpawnZ,
		Yaw:            resp.SpawnYaw,
		Alive:          true,
		SpawnX:         resp.SpawnX,
		SpawnY:         resp.SpawnY,
		SpawnZ:         resp.SpawnZ,
		SpawnYaw:       resp.SpawnYaw,
		LastMoveAt:     time.Now(),
		SkillCooldowns: make(map[uint32]time.Time),
	}
	_ = svc.SpawnEntity(key, ent, sess.ID())
}

func (svc *WorldCombatService) HandleMessage(msg IncomingMessage) bool {
	if msg.Session == nil || msg.Codec == nil {
		return false
	}
	switch codec := msg.Codec.(type) {
	case *PlayerMoveSyncPacket:
		_ = svc.HandlePlayerMove(msg.Session, codec)
		return true
	case *CombatActionCastPacket:
		_ = svc.HandleCombatCast(msg.Session, codec)
		return true
	default:
		return false
	}
}

func (svc *WorldCombatService) HandlePlayerMove(sess *Session, req *PlayerMoveSyncPacket) error {
	if sess == nil || req == nil {
		return errors.New("world: nil session or move packet")
	}
	ident := sess.Identity()
	entityID := req.EntityID
	if entityID == 0 {
		entityID = ident.EntityID
	}
	if ident.EntityID != 0 && entityID != ident.EntityID {
		return fmt.Errorf("%w: session owns entity %d, got %d", ErrInvalidTarget, ident.EntityID, entityID)
	}
	if err := svc.validateCoordinates(req.PosX, req.PosY, req.PosZ); err != nil {
		return err
	}

	svc.mu.RLock()
	key, ok := svc.entityToKey[entityID]
	svc.mu.RUnlock()
	if !ok {
		return ErrEntityNotFound
	}

	zone := svc.GetOrCreateZone(key)
	now := time.Now()
	tick := svc.serverTick.Add(1)

	zone.mu.Lock()
	ent, exists := zone.entities[entityID]
	if !exists {
		zone.mu.Unlock()
		return ErrEntityNotFound
	}
	if !ent.Alive {
		zone.mu.Unlock()
		return ErrEntityDead
	}

	dt := now.Sub(ent.LastMoveAt).Seconds()
	if dt < 0.01 {
		dt = 0.01
	}
	if dt > 2.0 {
		dt = 2.0
	}
	dist := distance3D(ent.PosX, ent.PosY, ent.PosZ, req.PosX, req.PosY, req.PosZ)
	allowedSpeed := ent.MoveSpeed
	if allowedSpeed <= 0 || allowedSpeed > svc.cfg.MaxMoveSpeedUE {
		allowedSpeed = svc.cfg.MaxMoveSpeedUE
	}
	maxAllowedDist := float64(allowedSpeed) * dt * float64(svc.cfg.SpeedToleranceMult)
	if dist > maxAllowedDist && dist > 150.0 {
		zone.mu.Unlock()
		return fmt.Errorf("%w: dist=%.2f, maxAllowed=%.2f", ErrMovementTooFast, dist, maxAllowedDist)
	}

	ent.PosX = req.PosX
	ent.PosY = req.PosY
	ent.PosZ = req.PosZ
	ent.Yaw = req.Yaw
	ent.LastMoveAt = now
	zone.mu.Unlock()

	svc.broadcastToZone(key, &PlayerMoveNotifyPacket{
		EntityID:   entityID,
		PosX:       req.PosX,
		PosY:       req.PosY,
		PosZ:       req.PosZ,
		Yaw:        req.Yaw,
		MoveFlags:  req.MoveFlags,
		ServerTick: tick,
	}, sess.ID())
	return nil
}

func (svc *WorldCombatService) HandleCombatCast(sess *Session, req *CombatActionCastPacket) error {
	if sess == nil || req == nil {
		return errors.New("combat: nil session or cast packet")
	}
	ident := sess.Identity()
	casterID := req.CasterID
	if casterID == 0 {
		casterID = ident.EntityID
	}
	if ident.EntityID != 0 && casterID != ident.EntityID {
		return fmt.Errorf("%w: caster %d does not match session entity %d", ErrInvalidTarget, casterID, ident.EntityID)
	}

	svc.mu.RLock()
	key, ok := svc.entityToKey[casterID]
	skill, skillOK := svc.skills[req.SkillID]
	svc.mu.RUnlock()
	if !ok {
		return ErrEntityNotFound
	}
	if !skillOK {
		return fmt.Errorf("%w: skill %d", ErrUnknownSkill, req.SkillID)
	}

	zone := svc.GetOrCreateZone(key)
	now := time.Now()
	var (
		dmgEvent  *CombatDamageEventPacket
		deathPkt  *EntityDeathNotifyPacket
		expEarned uint64
		casterUID uint64
	)

	zone.mu.Lock()
	caster, casterExists := zone.entities[casterID]
	target, targetExists := zone.entities[req.TargetID]
	if !casterExists || !targetExists {
		zone.mu.Unlock()
		return ErrEntityNotFound
	}
	if !caster.Alive || !target.Alive || target.HP == 0 {
		zone.mu.Unlock()
		return ErrEntityDead
	}
	if caster.EntityID == target.EntityID {
		zone.mu.Unlock()
		return ErrInvalidTarget
	}
	if readyAt, onCD := caster.SkillCooldowns[skill.SkillID]; onCD && now.Before(readyAt) {
		zone.mu.Unlock()
		return ErrSkillOnCooldown
	}
	dist := distance3D(caster.PosX, caster.PosY, caster.PosZ, target.PosX, target.PosY, target.PosZ)
	if float32(dist) > skill.MaxRange {
		zone.mu.Unlock()
		return fmt.Errorf("%w: dist=%.1f > range=%.1f", ErrTargetOutOfRange, dist, skill.MaxRange)
	}

	if skill.Cooldown > 0 {
		caster.SkillCooldowns[skill.SkillID] = now.Add(skill.Cooldown)
	}

	rawDmg := float64(caster.AttackPower)*skill.DamageMult + float64(skill.FlatBonus)
	mitigation := float64(target.Defense) * 0.45
	netDmg := rawDmg - mitigation
	if netDmg < 5.0 {
		netDmg = 5.0
	}

	isCrit := false
	if skill.CritChancePct > 0 {
		mod := float64((uint64(now.UnixNano())/1000)%100) + 0.5
		if mod < skill.CritChancePct {
			isCrit = true
			mult := skill.CritMultiplier
			if mult <= 1.0 {
				mult = 1.5
			}
			netDmg *= mult
		}
	}

	damage := uint32(netDmg)
	if damage == 0 {
		damage = 1
	}

	if damage >= target.HP {
		target.HP = 0
		target.Alive = false
		target.DiedAt = now
		if target.EntityType == EntityTypeMonster {
			target.RespawnAt = now.Add(svc.cfg.MonsterRespawnDelay)
		}
		expEarned = skill.ExpReward
		caster.Exp += expEarned
		casterUID = caster.UserUID
		deathPkt = &EntityDeathNotifyPacket{EntityID: target.EntityID, KillerID: caster.EntityID}
	} else {
		target.HP -= damage
	}

	dmgEvent = &CombatDamageEventPacket{
		CasterID:    caster.EntityID,
		TargetID:    target.EntityID,
		SkillID:     skill.SkillID,
		Damage:      damage,
		IsCritical:  isCrit,
		RemainingHP: target.HP,
		MaxHP:       target.MaxHP,
	}
	zone.mu.Unlock()

	if dmgEvent != nil {
		svc.broadcastToZone(key, dmgEvent, 0)
	}
	if deathPkt != nil {
		svc.broadcastToZone(key, deathPkt, 0)
	}
	if expEarned > 0 && svc.store != nil && casterUID != 0 && ident.CharID != 0 {
		_ = svc.store.UpdateCharacterSpawn(ident.CharID, casterUID, key.ZoneID, caster.PosX, caster.PosY, caster.PosZ, caster.Yaw)
	}
	return nil
}

func (svc *WorldCombatService) validateCoordinates(x, y, z float32) error {
	if isNaNOrInf32(x) || isNaNOrInf32(y) || isNaNOrInf32(z) {
		return ErrOutOfZoneBounds
	}
	limit := svc.cfg.ZoneHalfExtentXY
	if x < -limit || x > limit || y < -limit || y > limit || z < svc.cfg.MinZ || z > svc.cfg.MaxZ {
		return ErrOutOfZoneBounds
	}
	return nil
}

func (svc *WorldCombatService) broadcastToZone(key ZoneChannelKey, codec PacketCodec, excludeSessionID uint64) {
	if codec == nil || svc.sessionManager == nil {
		return
	}
	zone := svc.GetOrCreateZone(key)
	zone.mu.RLock()
	var targetSessions []uint64
	for _, ent := range zone.entities {
		if ent.EntityType == EntityTypePlayer && ent.SessionID != 0 && ent.SessionID != excludeSessionID {
			targetSessions = append(targetSessions, ent.SessionID)
		}
	}
	zone.mu.RUnlock()

	for _, sid := range targetSessions {
		if sess, ok := svc.sessionManager.GetByID(sid); ok {
			_ = sess.SendCodec(codec, FlagNone)
		}
	}
}

func (svc *WorldCombatService) worldLoop() {
	defer svc.wg.Done()
	ticker := time.NewTicker(svc.cfg.TickInterval)
	defer ticker.Stop()

	for {
		select {
		case <-svc.ctx.Done():
			return
		case now := <-ticker.C:
			svc.serverTick.Add(1)
			svc.processRespawns(now)
		}
	}
}

func (svc *WorldCombatService) processRespawns(now time.Time) {
	svc.mu.RLock()
	keys := make([]ZoneChannelKey, 0, len(svc.zones))
	for k := range svc.zones {
		keys = append(keys, k)
	}
	svc.mu.RUnlock()

	for _, key := range keys {
		zone := svc.GetOrCreateZone(key)
		var respawned []*EntitySpawnNotifyPacket

		zone.mu.Lock()
		for _, ent := range zone.entities {
			if ent.EntityType == EntityTypeMonster && !ent.Alive && !ent.RespawnAt.IsZero() && now.After(ent.RespawnAt) {
				ent.Alive = true
				ent.HP = ent.MaxHP
				ent.PosX = ent.SpawnX
				ent.PosY = ent.SpawnY
				ent.PosZ = ent.SpawnZ
				ent.Yaw = ent.SpawnYaw
				ent.LastMoveAt = now
				respawned = append(respawned, entityToSpawnPacket(ent))
			}
		}
		zone.mu.Unlock()

		for _, pkt := range respawned {
			svc.broadcastToZone(key, pkt, 0)
		}
	}
}

func entityToSpawnPacket(ent *WorldEntity) *EntitySpawnNotifyPacket {
	return &EntitySpawnNotifyPacket{
		EntityID:     ent.EntityID,
		CharID:       ent.CharID,
		Name:         ent.Name,
		EntityType:   ent.EntityType,
		ClassOrMobID: ent.ClassOrMobID,
		Level:        ent.Level,
		HP:           ent.HP,
		MaxHP:        ent.MaxHP,
		PosX:         ent.PosX,
		PosY:         ent.PosY,
		PosZ:         ent.PosZ,
		Yaw:          ent.Yaw,
	}
}

func statsForClassID(classID uint8) (maxHP uint32, atk uint32, def uint32, moveSpeed float32) {
	switch classID {
	case ClassWarrior:
		return 1800, 130, 65, 580.0
	case ClassWizard:
		return 1250, 175, 35, 560.0
	case ClassBerserk:
		return 2100, 155, 55, 570.0
	case ClassAssassin:
		return 1400, 165, 40, 650.0
	case ClassArcher:
		return 1350, 160, 40, 620.0
	default:
		return 1500, 120, 40, 580.0
	}
}

func distance3D(x1, y1, z1, x2, y2, z2 float32) float64 {
	dx := float64(x2 - x1)
	dy := float64(y2 - y1)
	dz := float64(z2 - z1)
	sum := dx*dx + dy*dy + dz*dz
	if sum <= 0 {
		return 0
	}
	guess := sum
	for i := 0; i < 16; i++ {
		if guess == 0 {
			break
		}
		guess = 0.5 * (guess + sum/guess)
	}
	return guess
}

func isNaNOrInf32(f float32) bool {
	return f != f || f > 3.4028234e+38 || f < -3.4028234e+38
}
"""

SERVER_RUNTIME_GO = """package protocol

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"time"
)

const (
	ResultItemNotFound uint32 = 4001
	ResultInvalidSlot  uint32 = 4002
)

type ItemTemplateDef struct {
	TemplateID uint32
	Name       string
	SlotType   uint8
	BaseHP     uint32
	BaseATK    uint32
	BaseDEF    uint32
	BasePower  uint32
}

type InventoryItemRecord struct {
	ItemUID    uint64 `json:"item_uid"`
	CharID     uint64 `json:"char_id"`
	TemplateID uint32 `json:"template_id"`
	Count      uint32 `json:"count"`
	EnhanceLvl uint16 `json:"enhance_lvl"`
	Equipped   bool   `json:"equipped"`
}

func (r InventoryItemRecord) ToPacket(tpl ItemTemplateDef) InventoryItemPacket {
	bonus := tpl.BasePower + uint32(r.EnhanceLvl)*120
	return InventoryItemPacket{
		ItemUID:      r.ItemUID,
		ItemTemplate: r.TemplateID,
		Count:        r.Count,
		EnhanceLvl:   r.EnhanceLvl,
		Equipped:     r.Equipped,
		PowerBonus:   bonus,
	}
}

type CharacterWalletAndInventory struct {
	CharID uint64                `json:"char_id"`
	Gold   uint64                `json:"gold"`
	Gems   uint32                `json:"gems"`
	Items  []InventoryItemRecord `json:"items"`
}

type PersistentSnapshot struct {
	SavedAt     time.Time                                `json:"saved_at"`
	Accounts    []AccountRecord                          `json:"accounts"`
	Characters  []CharacterRecord                        `json:"characters"`
	Inventories map[uint64]CharacterWalletAndInventory `json:"inventories"`
}

type ProgressionInventoryService struct {
	mu           sync.RWMutex
	store        *MemoryAuthCharacterStore
	worldService *WorldCombatService
	templates    map[uint32]ItemTemplateDef
	inventories  map[uint64]*CharacterWalletAndInventory
	nextItemUID  atomic.Uint64
	savePath     string
}

func NewProgressionInventoryService(
	store *MemoryAuthCharacterStore,
	worldService *WorldCombatService,
	savePath string,
) *ProgressionInventoryService {
	if store == nil {
		store = NewMemoryAuthCharacterStore()
	}
	svc := &ProgressionInventoryService{
		store:        store,
		worldService: worldService,
		templates:    make(map[uint32]ItemTemplateDef),
		inventories:  make(map[uint64]*CharacterWalletAndInventory),
		savePath:     savePath,
	}
	svc.nextItemUID.Store(8000000)
	svc.registerDefaultItems()
	return svc
}

func (svc *ProgressionInventoryService) registerDefaultItems() {
	svc.templates[5001] = ItemTemplateDef{5001, "ObsidianGreataxe", 1, 120, 85, 15, 450}
	svc.templates[5002] = ItemTemplateDef{5002, "ShadowPlateArmor", 2, 420, 20, 65, 520}
	svc.templates[5003] = ItemTemplateDef{5003, "AbyssalSignetRing", 3, 150, 45, 25, 340}
}

func (svc *ProgressionInventoryService) EnsureStarterInventory(charID uint64) CharacterWalletAndInventory {
	svc.mu.Lock()
	defer svc.mu.Unlock()

	if inv, ok := svc.inventories[charID]; ok {
		return cloneInventory(*inv)
	}
	inv := &CharacterWalletAndInventory{
		CharID: charID,
		Gold:   25000,
		Gems:   150,
		Items: []InventoryItemRecord{
			{ItemUID: svc.nextItemUID.Add(1), CharID: charID, TemplateID: 5001, Count: 1, EnhanceLvl: 1, Equipped: true},
			{ItemUID: svc.nextItemUID.Add(1), CharID: charID, TemplateID: 5002, Count: 1, EnhanceLvl: 0, Equipped: true},
			{ItemUID: svc.nextItemUID.Add(1), CharID: charID, TemplateID: 5003, Count: 1, EnhanceLvl: 0, Equipped: false},
		},
	}
	svc.inventories[charID] = inv
	return cloneInventory(*inv)
}

func (svc *ProgressionInventoryService) HandleMessage(msg IncomingMessage) bool {
	if msg.Session == nil || msg.Codec == nil {
		return false
	}
	switch codec := msg.Codec.(type) {
	case *EquipItemRequestPacket:
		svc.handleEquipItem(msg.Session, codec)
		return true
	case *ProgressionSyncPacket:
		svc.handleProgressionSyncRequest(msg.Session, codec)
		return true
	default:
		return false
	}
}

func (svc *ProgressionInventoryService) handleEquipItem(sess *Session, req *EquipItemRequestPacket) {
	ident := sess.Identity()
	if ident.UserUID == 0 {
		_ = sess.SendCodec(&EquipItemResponsePacket{ResultCode: ResultSessionStateError, CharID: req.CharID, ItemUID: req.ItemUID, Equipped: req.Equip}, FlagNone)
		return
	}
	charID := req.CharID
	if charID == 0 {
		charID = ident.CharID
	}
	ch, err := svc.store.GetCharacter(charID, ident.UserUID)
	if err != nil {
		_ = sess.SendCodec(&EquipItemResponsePacket{ResultCode: ResultCharacterNotFound, CharID: charID, ItemUID: req.ItemUID, Equipped: req.Equip}, FlagNone)
		return
	}

	svc.EnsureStarterInventory(charID)
	svc.mu.Lock()
	inv := svc.inventories[charID]
	targetIdx := -1
	for i := range inv.Items {
		if inv.Items[i].ItemUID == req.ItemUID {
			targetIdx = i
			break
		}
	}
	if targetIdx < 0 {
		svc.mu.Unlock()
		_ = sess.SendCodec(&EquipItemResponsePacket{ResultCode: ResultItemNotFound, CharID: charID, ItemUID: req.ItemUID, Equipped: req.Equip}, FlagNone)
		return
	}

	targetItem := &inv.Items[targetIdx]
	targetTpl := svc.templates[targetItem.TemplateID]
	if req.Equip {
		for i := range inv.Items {
			if i == targetIdx {
				continue
			}
			otherTpl := svc.templates[inv.Items[i].TemplateID]
			if targetTpl.SlotType != 0 && otherTpl.SlotType == targetTpl.SlotType {
				inv.Items[i].Equipped = false
			}
		}
		targetItem.Equipped = true
	} else {
		targetItem.Equipped = false
	}

	equippedState := targetItem.Equipped
	invCopy := cloneInventory(*inv)
	svc.mu.Unlock()

	maxHP, atk, def, cp := svc.computeStats(ch.ClassID, ch.Level, invCopy)
	svc.store.mu.Lock()
	if rec, ok := svc.store.charsByID[charID]; ok {
		rec.CombatPower = cp
	}
	svc.store.mu.Unlock()

	if svc.worldService != nil && ident.EntityID != 0 {
		svc.worldService.ApplyProgressionBonuses(ident.EntityID, ch.Level, ch.Exp, maxHP, atk, def)
	}

	_ = sess.SendCodec(&EquipItemResponsePacket{
		ResultCode:  ResultOK,
		CharID:      charID,
		ItemUID:     req.ItemUID,
		Equipped:    equippedState,
		CombatPower: cp,
	}, FlagNone)
	svc.sendInventoryAndProgression(sess, charID, ch)
}

func (svc *ProgressionInventoryService) handleProgressionSyncRequest(sess *Session, req *ProgressionSyncPacket) {
	ident := sess.Identity()
	if ident.UserUID == 0 {
		return
	}
	charID := req.CharID
	if charID == 0 {
		charID = ident.CharID
	}
	ch, err := svc.store.GetCharacter(charID, ident.UserUID)
	if err != nil {
		return
	}
	inv := svc.EnsureStarterInventory(charID)
	svc.sendInventoryAndProgressionWithInv(sess, ch, inv)
}

func (svc *ProgressionInventoryService) AwardExperience(sess *Session, charID uint64, expGain uint64) {
	if expGain == 0 {
		return
	}
	ident := sess.Identity()
	if ident.UserUID == 0 {
		return
	}

	svc.store.mu.Lock()
	ch, ok := svc.store.charsByID[charID]
	if !ok || ch.UserUID != ident.UserUID {
		svc.store.mu.Unlock()
		return
	}
	ch.Exp += expGain
	for ch.Level < 100 {
		needed := requiredExpForLevel(ch.Level)
		if ch.Exp < needed {
			break
		}
		ch.Exp -= needed
		ch.Level++
	}
	inv := svc.EnsureStarterInventory(charID)
	maxHP, atk, def, cp := svc.computeStats(ch.ClassID, ch.Level, inv)
	ch.CombatPower = cp
	updatedChar := *ch
	svc.store.mu.Unlock()

	if svc.worldService != nil && ident.EntityID != 0 {
		svc.worldService.ApplyProgressionBonuses(ident.EntityID, updatedChar.Level, updatedChar.Exp, maxHP, atk, def)
	}
	svc.sendInventoryAndProgressionWithInv(sess, updatedChar, inv)
}

func (svc *ProgressionInventoryService) sendInventoryAndProgression(sess *Session, charID uint64, ch CharacterRecord) {
	inv := svc.EnsureStarterInventory(charID)
	svc.sendInventoryAndProgressionWithInv(sess, ch, inv)
}

func (svc *ProgressionInventoryService) sendInventoryAndProgressionWithInv(sess *Session, ch CharacterRecord, inv CharacterWalletAndInventory) {
	maxHP, atk, def, cp := svc.computeStats(ch.ClassID, ch.Level, inv)
	pktItems := make([]InventoryItemPacket, 0, len(inv.Items))
	for _, it := range inv.Items {
		tpl := svc.templates[it.TemplateID]
		pktItems = append(pktItems, it.ToPacket(tpl))
	}

	_ = sess.SendCodec(&InventoryUpdatePacket{
		CharID: ch.CharID,
		Gold:   inv.Gold,
		Gems:   inv.Gems,
		Items:  pktItems,
	}, FlagNone)

	_ = sess.SendCodec(&ProgressionSyncPacket{
		CharID:      ch.CharID,
		Level:       ch.Level,
		Exp:         ch.Exp,
		NextLevelXP: requiredExpForLevel(ch.Level),
		CombatPower: cp,
		MaxHP:       maxHP,
		AttackPower: atk,
		Defense:     def,
	}, FlagNone)
}

func (svc *ProgressionInventoryService) computeStats(classID uint8, level uint16, inv CharacterWalletAndInventory) (maxHP uint32, atk uint32, def uint32, combatPower uint32) {
	baseHP, baseATK, baseDEF, _ := statsForClassID(classID)
	lvlBonus := uint32(level) - 1

	maxHP = baseHP + lvlBonus*140
	atk = baseATK + lvlBonus*18
	def = baseDEF + lvlBonus*8
	combatPower = baseCombatPowerForClass(classID) + lvlBonus*195

	for _, it := range inv.Items {
		if !it.Equipped {
			continue
		}
		tpl := svc.templates[it.TemplateID]
		enhMult := 1.0 + float64(it.EnhanceLvl)*0.12
		maxHP += uint32(float64(tpl.BaseHP) * enhMult)
		atk += uint32(float64(tpl.BaseATK) * enhMult)
		def += uint32(float64(tpl.BaseDEF) * enhMult)
		combatPower += uint32(float64(tpl.BasePower)*enhMult) + uint32(it.EnhanceLvl)*120
	}
	return maxHP, atk, def, combatPower
}

func requiredExpForLevel(level uint16) uint64 {
	if level == 0 {
		level = 1
	}
	return uint64(level) * uint64(level) * 150
}

func (svc *ProgressionInventoryService) SaveToDisk(targetPath string) error {
	path := targetPath
	if path == "" {
		path = svc.savePath
	}
	if path == "" {
		return errors.New("persistence: no save file path configured")
	}

	svc.store.mu.RLock()
	accounts := make([]AccountRecord, 0, len(svc.store.accountsByIDx))
	for _, acc := range svc.store.accountsByIDx {
		accounts = append(accounts, *acc)
	}
	chars := make([]CharacterRecord, 0, len(svc.store.charsByID))
	for _, ch := range svc.store.charsByID {
		chars = append(chars, *ch)
	}
	svc.store.mu.RUnlock()

	svc.mu.RLock()
	invs := make(map[uint64]CharacterWalletAndInventory, len(svc.inventories))
	for k, v := range svc.inventories {
		invs[k] = cloneInventory(*v)
	}
	svc.mu.RUnlock()

	snap := PersistentSnapshot{
		SavedAt:     time.Now().UTC(),
		Accounts:    accounts,
		Characters:  chars,
		Inventories: invs,
	}

	raw, err := json.MarshalIndent(snap, "", "  ")
	if err != nil {
		return fmt.Errorf("persistence: marshal failed: %w", err)
	}

	dir := filepath.Dir(path)
	if dir != "" && dir != "." {
		if mkErr := os.MkdirAll(dir, 0o755); mkErr != nil {
			return fmt.Errorf("persistence: mkdir failed: %w", mkErr)
		}
	}

	tmpPath := path + ".tmp"
	if wErr := os.WriteFile(tmpPath, raw, 0o600); wErr != nil {
		return fmt.Errorf("persistence: write temp file failed: %w", wErr)
	}
	if rErr := os.Rename(tmpPath, path); rErr != nil {
		return fmt.Errorf("persistence: atomic rename failed: %w", rErr)
	}
	return nil
}

func (svc *ProgressionInventoryService) LoadFromDisk(sourcePath string) error {
	path := sourcePath
	if path == "" {
		path = svc.savePath
	}
	if path == "" {
		return nil
	}

	raw, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return fmt.Errorf("persistence: read file failed: %w", err)
	}

	var snap PersistentSnapshot
	if uErr := json.Unmarshal(raw, &snap); uErr != nil {
		return fmt.Errorf("persistence: unmarshal failed: %w", uErr)
	}

	var maxUID, maxCID, maxItemUID uint64

	svc.store.mu.Lock()
	for _, acc := range snap.Accounts {
		copyAcc := acc
		svc.store.accountsByID[copyAcc.AccountID] = &copyAcc
		svc.store.accountsByIDx[copyAcc.UserUID] = &copyAcc
		if copyAcc.UserUID > maxUID {
			maxUID = copyAcc.UserUID
		}
	}
	for _, ch := range snap.Characters {
		copyCh := ch
		svc.store.charsByID[copyCh.CharID] = &copyCh
		svc.store.charIDsByUID[copyCh.UserUID] = append(svc.store.charIDsByUID[copyCh.UserUID], copyCh.CharID)
		if copyCh.CharID > maxCID {
			maxCID = copyCh.CharID
		}
	}
	if maxUID >= svc.store.nextUserUID.Load() {
		svc.store.nextUserUID.Store(maxUID)
	}
	if maxCID >= svc.store.nextCharID.Load() {
		svc.store.nextCharID.Store(maxCID)
	}
	svc.store.mu.Unlock()

	svc.mu.Lock()
	for charID, inv := range snap.Inventories {
		copyInv := cloneInventory(inv)
		svc.inventories[charID] = &copyInv
		for _, it := range copyInv.Items {
			if it.ItemUID > maxItemUID {
				maxItemUID = it.ItemUID
			}
		}
	}
	if maxItemUID >= svc.nextItemUID.Load() {
		svc.nextItemUID.Store(maxItemUID)
	}
	svc.mu.Unlock()
	return nil
}

func cloneInventory(src CharacterWalletAndInventory) CharacterWalletAndInventory {
	dst := CharacterWalletAndInventory{
		CharID: src.CharID,
		Gold:   src.Gold,
		Gems:   src.Gems,
		Items:  make([]InventoryItemRecord, len(src.Items)),
	}
	copy(dst.Items, src.Items)
	return dst
}

type ServerConfig struct {
	ListenAddr       string
	SaveFilePath     string
	AutoSaveInterval time.Duration
	Session          SessionConfig
	Auth             AuthCharacterConfig
	World            WorldConfig
}

func DefaultServerConfig() ServerConfig {
	return ServerConfig{
		ListenAddr:       "0.0.0.0:9000",
		SaveFilePath:     "./data/dr_v169_state.json",
		AutoSaveInterval: 60 * time.Second,
		Session:          DefaultSessionConfig(),
		Auth:             DefaultAuthCharacterConfig(),
		World:            DefaultWorldConfig(),
	}
}

type PrivateServerRuntime struct {
	cfg          ServerConfig
	registry     *Registry
	store        *MemoryAuthCharacterStore
	sessionMgr   *SessionManager
	authService  *AuthCharacterService
	worldService *WorldCombatService
	progService  *ProgressionInventoryService

	mu       sync.Mutex
	listener net.Listener
	running  bool
	ctx      context.Context
	cancel   context.CancelFunc
	wg       sync.WaitGroup
}

func NewPrivateServerRuntime(cfg ServerConfig) *PrivateServerRuntime {
	if cfg.ListenAddr == "" {
		cfg.ListenAddr = DefaultServerConfig().ListenAddr
	}
	if cfg.AutoSaveInterval <= 0 {
		cfg.AutoSaveInterval = DefaultServerConfig().AutoSaveInterval
	}

	ctx, cancel := context.WithCancel(context.Background())
	registry := NewRegistry()
	store := NewMemoryAuthCharacterStore()

	rt := &PrivateServerRuntime{
		cfg:      cfg,
		registry: registry,
		store:    store,
		ctx:      ctx,
		cancel:   cancel,
	}

	rt.sessionMgr = NewSessionManager(cfg.Session, registry, rt.dispatchIncomingMessage, rt.handleSessionClosed)
	rt.authService = NewAuthCharacterService(cfg.Auth, store, rt.sessionMgr)
	rt.worldService = NewWorldCombatService(cfg.World, rt.sessionMgr, store)
	rt.progService = NewProgressionInventoryService(store, rt.worldService, cfg.SaveFilePath)
	return rt
}

func (rt *PrivateServerRuntime) Registry() *Registry { return rt.registry }
func (rt *PrivateServerRuntime) Store() *MemoryAuthCharacterStore { return rt.store }
func (rt *PrivateServerRuntime) SessionManager() *SessionManager { return rt.sessionMgr }
func (rt *PrivateServerRuntime) AuthService() *AuthCharacterService { return rt.authService }
func (rt *PrivateServerRuntime) WorldService() *WorldCombatService { return rt.worldService }
func (rt *PrivateServerRuntime) ProgressionService() *ProgressionInventoryService { return rt.progService }

func (rt *PrivateServerRuntime) Start() error {
	rt.mu.Lock()
	if rt.running {
		rt.mu.Unlock()
		return errors.New("server: runtime already running")
	}
	if err := rt.progService.LoadFromDisk(rt.cfg.SaveFilePath); err != nil {
		rt.mu.Unlock()
		return err
	}
	ln, err := net.Listen("tcp", rt.cfg.ListenAddr)
	if err != nil {
		rt.mu.Unlock()
		return fmt.Errorf("server: failed to listen on %s: %w", rt.cfg.ListenAddr, err)
	}
	rt.listener = ln
	rt.running = true
	rt.mu.Unlock()

	rt.worldService.Start()
	rt.sessionMgr.Start()

	rt.wg.Add(2)
	go rt.acceptLoop()
	go rt.autoSaveLoop()
	return nil
}

func (rt *PrivateServerRuntime) Addr() string {
	rt.mu.Lock()
	defer rt.mu.Unlock()
	if rt.listener == nil {
		return rt.cfg.ListenAddr
	}
	return rt.listener.Addr().String()
}

func (rt *PrivateServerRuntime) Stop() error {
	rt.mu.Lock()
	if !rt.running {
		rt.mu.Unlock()
		return nil
	}
	rt.running = false
	ln := rt.listener
	rt.mu.Unlock()

	rt.cancel()
	if ln != nil {
		_ = ln.Close()
	}

	rt.sessionMgr.Stop()
	rt.worldService.Stop()
	rt.wg.Wait()
	return rt.progService.SaveToDisk(rt.cfg.SaveFilePath)
}

func (rt *PrivateServerRuntime) acceptLoop() {
	defer rt.wg.Done()
	for {
		conn, err := rt.listener.Accept()
		if err != nil {
			select {
			case <-rt.ctx.Done():
				return
			default:
				continue
			}
		}
		if _, acceptErr := rt.sessionMgr.AcceptConnection(conn); acceptErr != nil {
			_ = conn.Close()
		}
	}
}

func (rt *PrivateServerRuntime) autoSaveLoop() {
	defer rt.wg.Done()
	ticker := time.NewTicker(rt.cfg.AutoSaveInterval)
	defer ticker.Stop()

	for {
		select {
		case <-rt.ctx.Done():
			return
		case <-ticker.C:
			_ = rt.progService.SaveToDisk(rt.cfg.SaveFilePath)
		}
	}
}

func (rt *PrivateServerRuntime) dispatchIncomingMessage(msg IncomingMessage) {
	if msg.Session == nil || msg.Codec == nil {
		return
	}
	if rt.authService.HandleMessage(msg) {
		if enterResp, ok := msg.Codec.(*EnterWorldRequestPacket); ok && msg.Session.State() == StateInWorld {
			ident := msg.Session.Identity()
			if ch, err := rt.store.GetCharacter(enterResp.CharID, ident.UserUID); err == nil {
				rt.worldService.OnSessionEnterWorld(msg.Session, &EnterWorldResponsePacket{
					ResultCode: ResultOK,
					CharID:     ch.CharID,
					EntityID:   ident.EntityID,
					ZoneID:     ch.LastZoneID,
					SpawnX:     ch.PosX,
					SpawnY:     ch.PosY,
					SpawnZ:     ch.PosZ,
					SpawnYaw:   ch.Yaw,
				})
				rt.progService.sendInventoryAndProgression(msg.Session, ch.CharID, ch)
			}
		}
		return
	}
	if rt.progService.HandleMessage(msg) {
		return
	}
	if rt.worldService.HandleMessage(msg) {
		return
	}
}

func (rt *PrivateServerRuntime) handleSessionClosed(sess *Session, reason DisconnectReason) {
	_ = reason
	if sess == nil {
		return
	}
	ident := sess.Identity()
	if ident.EntityID != 0 {
		_ = rt.worldService.DespawnEntity(ident.EntityID, DespawnReasonLeave)
	}
	if ident.CharID != 0 && ident.UserUID != 0 {
		_ = rt.progService.SaveToDisk(rt.cfg.SaveFilePath)
	}
}
"""

APK_PATCHER_TOOL_PY = """#!/usr/bin/env python3
\"\"\"
Darkness Rises v1.69.0 - Lokalny Patcher APK / Archiwów Klienta
===============================================================
Narzędzie pomocnicze do:
- Inspekcji zawartości archiwum APK/ZIP (lista plików konfiguracyjnych, assetów, lib/).
- Tworzenia bezpiecznej kopii zapasowej (.bak) przed modyfikacją.
- Podmiany ciągów konfiguracyjnych / endpointów / adresów serwera w wybranych plikach
  wewnątrz archiwum APK/ZIP lub wstrzyknięcia pliku konfiguracyjnego `assets/dr_local_override.json`.
- Wypisania rekomendowanych komend `zipalign` oraz `apksigner` po modyfikacji.
\"\"\"

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path


def inspect_apk(apk_path: Path) -> None:
    if not apk_path.exists():
        print(f"[ERR] Plik nie istnieje: {apk_path}")
        return
    with zipfile.ZipFile(apk_path, "r") as zf:
        infos = zf.infolist()
        libs = [i.filename for i in infos if i.filename.startswith("lib/")]
        configs = [
            i.filename
            for i in infos
            if any(i.filename.lower().endswith(ext) for ext in (".json", ".xml", ".cfg", ".ini", ".txt", ".properties"))
        ]
        print(f"Archiwum: {apk_path} (wpisów: {len(infos)})")
        print(f"Biblioteki natywne (lib/): {len(libs)} -> {libs[:8]}")
        print(f"Pliki tekstowe/konfiguracyjne: {len(configs)} -> {configs[:12]}")


def patch_apk(
    apk_path: Path,
    out_path: Path,
    replacements: dict[str, str],
    override_cfg: dict[str, object] | None,
) -> None:
    if not apk_path.exists():
        raise FileNotFoundError(f"Brak pliku wejściowego APK: {apk_path}")

    backup_path = apk_path.with_suffix(apk_path.suffix + ".bak")
    if not backup_path.exists():
        shutil.copy2(apk_path, backup_path)
        print(f"[BACKUP] Utworzono kopię zapasową: {backup_path}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        with zipfile.ZipFile(apk_path, "r") as zin:
            zin.extractall(tmp_path)

        patched_files = 0
        if replacements:
            for file_path in tmp_path.rglob("*"):
                if not file_path.is_file():
                    continue
                try:
                    raw = file_path.read_bytes()
                    modified = raw
                    for old_s, new_s in replacements.items():
                        if old_s and old_s != new_s:
                            modified = modified.replace(old_s.encode("utf-8"), new_s.encode("utf-8"))
                    if modified != raw:
                        file_path.write_bytes(modified)
                        patched_files += 1
                except Exception:
                    continue

        if override_cfg is not None:
            cfg_target = tmp_path / "assets" / "dr_local_override.json"
            cfg_target.parent.mkdir(parents=True, exist_ok=True)
            cfg_target.write_text(json.dumps(override_cfg, indent=2, ensure_ascii=False), encoding="utf-8")

        with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in sorted(tmp_path.rglob("*")):
                if item.is_file():
                    arcname = item.relative_to(tmp_path).as_posix()
                    zout.write(item, arcname)

    print(f"[OK] Zapisano spatchowane archiwum: {out_path} (zmodyfikowanych plików: {patched_files})")
    print("[INFO] Jeśli instalujesz APK na urządzeniu Android, pamiętaj o wyrównaniu i podpisie:")
    print(f"       zipalign -p -f 4 {out_path} {out_path.with_suffix('.aligned.apk')}")
    print(f"       apksigner sign --ks debug.keystore {out_path.with_suffix('.aligned.apk')}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Darkness Rises v1.69.0 APK Patcher Toolkit")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ins = sub.add_parser("inspect", help="Pokaż podsumowanie zawartości APK/ZIP")
    p_ins.add_argument("apk", help="Ścieżka do pliku .apk")

    p_pat = sub.add_parser("patch", help="Podmień ciągi/endpointy i dołącz konfigurację lokalną")
    p_pat.add_argument("apk", help="Ścieżka do wejściowego .apk")
    p_pat.add_argument("--out", default="./dist/dr_v169_local_patched.apk", help="Ścieżka wyjściowego .apk")
    p_pat.add_argument("--replace", action="append", default=[], help="Para OLD=NEW (można podać wielokrotnie)")
    p_pat.add_argument("--host", default="127.0.0.1", help="Lokalny host serwera/mostka")
    p_pat.add_argument("--port", type=int, default=9000, help="Lokalny port TCP serwera/mostka")

    args = parser.parse_args()
    if args.cmd == "inspect":
        inspect_apk(Path(args.apk))
        return 0

    if args.cmd == "patch":
        repl_map: dict[str, str] = {}
        for item in args.replace:
            if "=" in item:
                k, v = item.split("=", 1)
                repl_map[k] = v
        override = {
            "game": "Darkness Rises",
            "version": "1.69.0",
            "local_server_host": args.host,
            "local_server_port": args.port,
            "mode": "local_private_or_bridge",
        }
        patch_apk(Path(args.apk), Path(args.out), repl_map, override)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
"""

README_DOC_MD = """# Darkness Rises v1.69.0 — Instrukcja i Dokumentacja Narzędzia

Narzędzie `dr_v169_server_bootstrap.py` łączy w jednym miejscu:
- **Lokalny serwer prywatny (`Go`)** dla protokołu/sesji/świata/walki/progresji/persystencji *Darkness Rises* (`v1.69.0`),
- **Aktywny Mostek TCP (`Active Bridge`)** przekierowujący ruch między klientem a lokalnym lub docelowym serwerem z podglądem ruchu i statystykami,
- **Narzędzie lokalnego patchera APK (`tools/apk_patcher_tool.py`)** ułatwiające inspekcję, podmianę wpisów konfiguracyjnych i przygotowanie lokalnej paczki klienta,
- **Panel WWW (`http://127.0.0.1:8080`)** do kontroli procesów, aktualizacji (`updates/*.json`), kopii zapasowych (`backups/`) i rollbacku.

---

## 1. Tryb 1: Samodzielny serwer lokalny (`Local Private Server`)

1. Uruchom skrypt panelu:
   ```bash
   python3 dr_v169_server_bootstrap.py --project-dir ./dr_v169_server --tcp-addr 0.0.0.0:9000 --panel-port 8080
   ```
```python:Termux Bootstrap & Default Hosts Context Manager:dr_v169_server_bootstrap.py
3. Serwer kompiluje binarkę `./bin/dr_server` (`go build ./cmd/server`), nasłuchuje na porcie TCP `9000` oraz zapisuje stan kont, postaci i ekwipunku w `./data/dr_v169_state.json`.
4. Domyślne konta startowe: `admin` / `admin123` oraz `player1` / `pass123` (z włączoną opcją automatycznej rejestracji nowych kont w `AuthCharacterConfig`).

---

## 2. Tryb 2: Aktywny Mostek oryginalnych/zewnętrznych serwerów na lokalny (`Active Bridge`)

Aktywny mostek pozwala przechwytywać połączenia TCP na wskazanym adresie lokalnym (np. `127.0.0.1:9010` lub lokalnie przekierowanym porcie docelowym) i kierować je do:
- **lokalnego serwera prywatnego** (np. `127.0.0.1:9000`), albo
- **wskazanego zdalnego/zewnętrznego endpointu** (np. `host:port`), przy jednoczesnym liczeniu bajtów i logowaniu ramek w panelu WWW.

### Jak używać z oryginalnym klientem gry:
1. W zakładce **Aktywny Mostek TCP** wpisz:
   - `Listen Addr` (np. `127.0.0.1:9010`),
   - `Target Addr` (np. `127.0.0.1:9000` dla lokalnego serwera lub docelowy `host:port`).
2. Kliknij **Uruchom mostek**.
3. Skieruj klienta gry (poprzez konfigurację lokalną, przekierowanie portów/DNS w sieci lokalnej lub spatchowany APK) na adres nasłuchu mostka.
4. Obserwuj na żywo aktywne połączenia, przesłane bajty oraz logi ramek w panelu WWW.

---

## 3. Tryb 3: Lokalny Patcher APK (`tools/apk_patcher_tool.py`)

Skrypt automatycznie generuje narzędzie `tools/apk_patcher_tool.py`, które pozwala przygotować lokalną paczkę klienta `.apk` do pracy z lokalnym serwerem lub mostkiem:

1. **Inspekcja archiwum APK:**
   ```bash
   python3 ./dr_v169_server/tools/apk_patcher_tool.py inspect sciezka/do/oryginalnego.apk
   ```
2. **Modyfikacja i wygenerowanie spatchowanego APK:**
   ```bash
   python3 ./dr_v169_server/tools/apk_patcher_tool.py patch sciezka/do/oryginalnego.apk \\
     --out ./dr_v169_server/dist/dr_v169_local.apk \\
     --host 127.0.0.1 --port 9000 \\
     --replace "stary.host.gry:9000=127.0.0.1:9000"
   ```
   *(Narzędzie automatycznie tworzy kopię zapasową `.bak` oryginalnego pliku i osadza `assets/dr_local_override.json`.)*
3. **Wyrównanie i podpisanie APK przed instalacją na Androidzie:**
   - Wyrównanie (`zipalign -p -f 4 ...`) oraz podpisanie (`apksigner sign ...`) są wymagane przez system Android po jakiejkolwiek modyfikacji zawartości archiwum APK.

---

## 4. Zarządzanie kolejnymi aktualizacjami (`Updates & Rollback`)

- Paczki aktualizacji znajdują się w katalogu `updates/update_*.json` lub można je tworzyć bezpośrednio w panelu WWW.
- Kliknięcie **Zastosuj** tworzy automatyczny snapshot plików w katalogu `backups/<wersja>_<znacznik_czasu>/`, zapisuje nowe pliki i aktualizuje `updates/manifest.json`.
- Kliknięcie **Rollback** przywraca pliki z ostatniego snapshotu danej wersji i cofa wpis w `manifest.json`.
"""

SAMPLE_UPDATE_169_1 = """{
  "version": "1.69.1-hotfix1",
  "title": "Shadow Rift Balance & Starter Gold Boost",
  "description": "Przykładowa aktualizacja dodająca notatki balansowe dla strefy 101.",
  "created_at": "2026-12-08T08:00:00Z",
  "env_overrides": {},
  "files": {
    "updates/patch_notes_1.69.1.txt": "Darkness Rises v1.69.1-hotfix1\\n- Poprawiono stabilność ponownego wejścia do strefy 101.\\n- Dodano wsparcie dla paczek aktualizacyjnych i aktywnego mostka.\\n"
  }
}
"""

SAMPLE_UPDATE_169_2 = """{
  "version": "1.69.2-event",
  "title": "Abyssal Raid Event Config",
  "description": "Kolejna aktualizacja przygotowująca konfigurację wydarzenia rajdowego.",
  "created_at": "2026-12-08T08:05:00Z",
  "env_overrides": {},
  "files": {
    "updates/event_abyssal_raid.json": "{\\n  \\"event_name\\": \\"Abyssal Warden Surge\\",\\n  \\"zone_id\\": 101,\\n  \\"exp_multiplier\\": 1.5,\\n  \\"active\\": true\\n}\\n"
  }
}
"""

DASHBOARD_HTML = """<!doctype html>
<html lang="pl">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Darkness Rises v1.69.0 — Server, Active Bridge &amp; APK Patcher Panel</title>
  <style>
    :root {
      --bg: #0b0f17;
      --panel: #121826;
      --panel-2: #182032;
      --text: #e6edf7;
      --muted: #93a1b8;
      --accent: #6366f1;
      --accent-2: #22c55e;
      --warn: #f59e0b;
      --danger: #ef4444;
      --border: #253047;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: Inter, Segoe UI, Roboto, Arial, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      padding: 16px 24px;
      background: var(--panel);
      border-bottom: 1px solid var(--border);
    }
    .brand { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
    .badge {
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
      background: rgba(99, 102, 241, 0.18);
      color: #a5b4fc;
      border: 1px solid rgba(99, 102, 241, 0.4);
    }
    .status-pill {
      padding: 5px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
    }
    .running { background: rgba(34, 197, 94, 0.16); color: #4ade80; border: 1px solid rgba(34, 197, 94, 0.4); }
    .stopped { background: rgba(239, 68, 68, 0.16); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.4); }
    nav.tabs {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      padding: 12px 24px 0;
      max-width: 1360px;
      margin: 0 auto;
    }
    nav.tabs button.tab-btn.active {
      background: var(--accent);
      border-color: var(--accent);
      color: #fff;
    }
    .tab-panel { display: none; }
    .tab-panel.active { display: grid; gap: 18px; }
    main {
      max-width: 1360px;
      margin: 16px auto 40px;
      padding: 0 20px;
      display: grid;
      gap: 18px;
    }
    .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr)); gap: 18px; }
    .card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px;
    }
    h2 { margin: 0 0 12px; font-size: 16px; }
    h3 { margin: 14px 0 6px; font-size: 14px; color: #c7d2fe; }
    .muted { color: var(--muted); font-size: 13px; }
    .controls { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 12px; }
    button {
      background: var(--panel-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 9px 14px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
    }
    button:hover { border-color: var(--accent); }
    button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
    button.success { background: #15803d; border-color: #22c55e; color: #fff; }
    button.danger { background: #991b1b; border-color: #ef4444; color: #fff; }
    input, textarea, select {
      width: 100%;
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 9px 12px;
      font-size: 13px;
      font-family: inherit;
      margin-bottom: 10px;
    }
    label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
    textarea { min-height: 80px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    pre.logs, pre.doc {
      background: #070a10;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px;
      max-height: 360px;
      overflow: auto;
      font-size: 12px;
      color: #cbd5e1;
      margin: 0;
      white-space: pre-wrap;
    }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 9px 8px; border-bottom: 1px solid var(--border); }
    th { color: var(--muted); font-size: 12px; }
    .tag-applied { color: #4ade80; font-weight: 700; }
    .tag-pending { color: #fbbf24; font-weight: 700; }
    .toast {
      position: fixed;
      right: 20px;
      bottom: 20px;
      background: var(--panel-2);
      border: 1px solid var(--accent);
      color: var(--text);
      padding: 12px 16px;
      border-radius: 12px;
      font-size: 13px;
      display: none;
      z-index: 99;
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <strong>Darkness Rises v1.69.0</strong>
      <span class="badge">Server + Active Bridge + APK Patcher</span>
      <span id="serverStatusBadge" class="status-pill stopped">SERVER: STOPPED</span>
      <span id="bridgeStatusBadge" class="status-pill stopped">BRIDGE: STOPPED</span>
    </div>
    <div class="muted" id="metaInfo">Wersja aktywna: — | Port TCP: —</div>
  </header>

  <nav class="tabs">
    <button class="tab-btn active" onclick="switchTab('tab-server', this)">1. Serwer i Aktualizacje</button>
    <button class="tab-btn" onclick="switchTab('tab-bridge', this)">2. Aktywny Mostek TCP</button>
    <button class="tab-btn" onclick="switchTab('tab-apk', this)">3. Lokalny Patcher APK</button>
    <button class="tab-btn" onclick="switchTab('tab-docs', this)">4. Instrukcja i Dokumentacja</button>
  </nav>

  <main>
    <!-- TAB 1: SERWER I AKTUALIZACJE -->
    <div id="tab-server" class="tab-panel active">
      <div class="grid-2">
        <section class="card">
          <h2>Kontrola lokalnego serwera Go</h2>
          <p class="muted">Zarządzaj procesem serwera prywatnego, budowaniem binarki oraz zapisem stanu świata.</p>
          <div style="font-size:13px; margin-top:8px;">
            <div>PID: <strong id="pidVal">—</strong> | Uptime: <strong id="uptimeVal">—</strong></div>
            <div>Ścieżka projektu: <code id="rootVal">—</code></div>
            <div>Plik stanu JSON: <code id="saveVal">—</code></div>
          </div>
          <div class="controls">
            <button class="success" onclick="apiAction('/api/server/start', {})">Start serwera</button>
            <button class="danger" onclick="apiAction('/api/server/stop', {})">Stop serwera</button>
            <button class="primary" onclick="apiAction('/api/server/restart', {})">Restart (Build + Run)</button>
            <button onclick="apiAction('/api/server/build', {})">Tylko go build</button>
          </div>
        </section>

        <section class="card">
          <h2>Utwórz nową aktualizację (Update Package)</h2>
          <p class="muted">Zdefiniuj kolejną wersję aktualizacji, opis oraz pliki konfiguracyjne / notatki do wdrożenia.</p>
          <input id="updVersion" placeholder="Np. 1.69.3-patch" />
          <input id="updTitle" placeholder="Tytuł aktualizacji, np. Balans umiejętności i dropu" />
          <input id="updTargetRel" value="updates/custom_patch_notes.txt" placeholder="Ścieżka pliku w projekcie" />
          <textarea id="updContent" placeholder="Treść pliku aktualizacyjnego lub konfiguracji..."></textarea>
          <button class="primary" onclick="createUpdate()">Zapisz paczkę aktualizacji</button>
        </section>
      </div>

      <section class="card">
        <h2>Kolejne aktualizacje i historia wdrożeń</h2>
        <table>
          <thead>
            <tr>
              <th>Wersja</th>
              <th>Tytuł</th>
              <th>Pliki</th>
              <th>Status</th>
              <th>Akcje</th>
            </tr>
          </thead>
          <tbody id="updatesBody"></tbody>
        </table>
      </section>
    </div>

    <!-- TAB 2: AKTYWNY MOSTEK TCP -->
    <div id="tab-bridge" class="tab-panel">
      <div class="grid-2">
        <section class="card">
          <h2>Aktywny Mostek (Active TCP Bridge)</h2>
          <p class="muted">
            Przekierowuje ruch TCP z lokalnego adresu nasłuchu do lokalnego serwera prywatnego lub docelowego endpointu,
            monitorując aktywne połączenia i przepływ bajtów.
          </p>
          <label for="bridgeListen">Adres nasłuchu mostka (Listen Addr)</label>
          <input id="bridgeListen" value="127.0.0.1:9010" />
          <label for="bridgeTarget">Adres docelowy przekierowania (Target Addr — np. lokalny serwer lub zdalny host:port)</label>
          <input id="bridgeTarget" value="127.0.0.1:9000" />
          <div class="controls">
            <button class="success" onclick="startBridge()">Uruchom mostek</button>
            <button class="danger" onclick="apiAction('/api/bridge/stop', {})">Zatrzymaj mostek</button>
          </div>
        </section>

        <section class="card">
          <h2>Statystyki i status mostka</h2>
          <div style="font-size:13px; line-height:1.7;">
            <div>Status: <strong id="bridgeStateText">STOPPED</strong></div>
            <div>Nasłuch: <code id="bridgeListenVal">—</code> -&gt; Cel: <code id="bridgeTargetVal">—</code></div>
            <div>Aktywne sesje mostka: <strong id="bridgeActiveConns">0</strong> | Łącznie połączeń: <strong id="bridgeTotalConns">0</strong></div>
            <div>Przesłane bajty (Klient -&gt; Cel): <strong id="bridgeC2S">0</strong> B</div>
            <div>Odebrane bajty (Cel -&gt; Klient): <strong id="bridgeS2C">0</strong> B</div>
          </div>
        </section>
      </div>
    </div>

    <!-- TAB 3: LOKALNY PATCHER APK -->
    <div id="tab-apk" class="tab-panel">
      <div class="grid-2">
        <section class="card">
          <h2>Lokalny Patcher APK (`tools/apk_patcher_tool.py`)</h2>
          <p class="muted">
            Uruchom inspekcję lub modyfikację archiwum `.apk` / `.zip` (tworzy kopię zapasową <code>.bak</code>,
            podmienia wskazane ciągi/endpointy oraz dodaje <code>assets/dr_local_override.json</code>).
          </p>
          <label for="apkInput">Ścieżka do pliku wejściowego (.apk / .zip)</label>
          <input id="apkInput" placeholder="/sciezka/do/DarknessRises_1.69.0.apk" />
          <label for="apkOutput">Ścieżka wyjściowego pliku (.apk)</label>
          <input id="apkOutput" value="./dist/dr_v169_local_patched.apk" />
          <label for="apkHost">Lokalny Host / IP dla konfiguracji</label>
          <input id="apkHost" value="127.0.0.1" />
          <label for="apkPort">Lokalny Port TCP</label>
          <input id="apkPort" value="9000" />
          <label for="apkReplace">Podmiany tekstowe (po jednej parze <code>STARY=NOWY</code> w linii)</label>
          <textarea id="apkReplace" placeholder="original.server.host:9000=127.0.0.1:9000"></textarea>
          <div class="controls">
            <button onclick="runApkTool('inspect')">Inspekcja APK</button>
            <button class="primary" onclick="runApkTool('patch')">Generuj spatchowany APK</button>
          </div>
        </section>

        <section class="card">
          <h2>Podpis i instalacja na urządzeniu</h2>
          <p class="muted">
            Po wygenerowaniu zmodyfikowanego archiwum APK zalecane jest wyrównanie i podpisanie paczki przed instalacją:
          </p>
          <pre class="doc">zipalign -p -f 4 ./dist/dr_v169_local_patched.apk ./dist/dr_v169_local_aligned.apk
apksigner sign --ks debug.keystore ./dist/dr_v169_local_aligned.apk</pre>
          <h3>Wskazówki pracy z oryginalnym klientem:</h3>
          <p class="muted">
            1. Zawsze zachowuj kopię zapasową oryginalnego pliku <code>.apk</code>.<br/>
            2. W przypadku mostka TCP możesz kierować ruch na port mostka (np. <code>127.0.0.1:9010</code>),
            a mostek przekaże go do serwera lokalnego (<code>127.0.0.1:9000</code>) lub innego wskazanego hosta.
          </p>
        </section>
      </div>
    </div>

    <!-- TAB 4: DOKUMENTACJA -->
    <div id="tab-docs" class="tab-panel">
      <section class="card">
        <h2>Pełna dokumentacja i instrukcja użycia</h2>
        <pre class="doc" id="docsBox">Ładowanie dokumentacji...</pre>
      </section>
    </div>

    <!-- WSPÓLNE LOGI I STAN -->
    <div class="grid-2">
      <section class="card">
        <h2>Logi serwera, mostka, patchera i menedżera (na żywo)</h2>
        <pre class="logs" id="logsBox">Ładowanie logów...</pre>
      </section>

      <section class="card">
        <h2>Podgląd zapisanego stanu (dr_v169_state.json)</h2>
        <pre class="logs" id="stateBox">Brak zapisanego stanu lub oczekiwanie na zapis...</pre>
      </section>
    </div>
  </main>

  <div class="toast" id="toast"></div>

  <script>
    function switchTab(tabId, btn) {
      document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
      const panel = document.getElementById(tabId);
      if (panel) panel.classList.add('active');
      if (btn) btn.classList.add('active');
    }

    function showToast(msg) {
      const el = document.getElementById('toast');
      el.textContent = msg;
      el.style.display = 'block';
      clearTimeout(window._toastTimer);
      window._toastTimer = setTimeout(() => { el.style.display = 'none'; }, 3400);
    }

    async function apiAction(url, bodyObj) {
      try {
        const res = await fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(bodyObj || {})
        });
        const data = await res.json();
        showToast(data.message || (data.ok ? 'Wykonano' : 'Błąd'));
        await refreshAll();
      } catch (e) {
        showToast('Błąd komunikacji z panelem: ' + e);
      }
    }

    async function createUpdate() {
      const version = document.getElementById('updVersion').value.trim();
      const title = document.getElementById('updTitle').value.trim();
      const relPath = document.getElementById('updTargetRel').value.trim();
      const content = document.getElementById('updContent').value;
      if (!version || !title) {
        showToast('Podaj wersję oraz tytuł aktualizacji.');
        return;
      }
      const files = {};
      if (relPath) files[relPath] = content;
      await apiAction('/api/updates/create', {
        version,
        title,
        description: title,
        files
      });
    }

    async function startBridge() {
      const listen_addr = document.getElementById('bridgeListen').value.trim();
      const target_addr = document.getElementById('bridgeTarget').value.trim();
      await apiAction('/api/bridge/start', { listen_addr, target_addr });
    }

    async function runApkTool(action) {
      const apk_path = document.getElementById('apkInput').value.trim();
      const out_path = document.getElementById('apkOutput').value.trim();
      const host = document.getElementById('apkHost').value.trim();
      const port = parseInt(document.getElementById('apkPort').value.trim() || '9000', 10);
      const replace_lines = document.getElementById('apkReplace').value.split('\\n').map(s => s.trim()).filter(Boolean);
      await apiAction('/api/apk/' + action, { apk_path, out_path, host, port, replace_lines });
    }

    async function refreshAll() {
      try {
        const res = await fetch('/api/status');
        const st = await res.json();

        const sBadge = document.getElementById('serverStatusBadge');
        if (st.server.running) {
          sBadge.textContent = 'SERVER: RUNNING';
          sBadge.className = 'status-pill running';
        } else {
          sBadge.textContent = 'SERVER: STOPPED';
          sBadge.className = 'status-pill stopped';
        }

        const bBadge = document.getElementById('bridgeStatusBadge');
        if (st.bridge.running) {
          bBadge.textContent = 'BRIDGE: RUNNING';
          bBadge.className = 'status-pill running';
        } else {
          bBadge.textContent = 'BRIDGE: STOPPED';
          bBadge.className = 'status-pill stopped';
        }

        document.getElementById('metaInfo').textContent =
          `Wersja aktywna: ${st.manifest.current_version || '1.69.0'} | Port TCP: ${st.server.listen_addr}`;
        document.getElementById('pidVal').textContent = st.server.pid || '—';
        document.getElementById('uptimeVal').textContent = st.server.uptime || '—';
        document.getElementById('rootVal').textContent = st.project_root;
        document.getElementById('saveVal').textContent = st.save_file;

        document.getElementById('bridgeStateText').textContent = st.bridge.running ? 'RUNNING' : 'STOPPED';
        document.getElementById('bridgeListenVal').textContent = st.bridge.listen_addr || '—';
        document.getElementById('bridgeTargetVal').textContent = st.bridge.target_addr || '—';
        document.getElementById('bridgeActiveConns').textContent = st.bridge.active_connections ?? 0;
        document.getElementById('bridgeTotalConns').textContent = st.bridge.total_connections ?? 0;
        document.getElementById('bridgeC2S').textContent = st.bridge.bytes_c2s ?? 0;
        document.getElementById('bridgeS2C').textContent = st.bridge.bytes_s2c ?? 0;

        const tbody = document.getElementById('updatesBody');
        tbody.innerHTML = '';
        for (const u of (st.updates || [])) {
          const tr = document.createElement('tr');
          const fileList = Object.keys(u.files || {}).join(', ') || '—';
          const statusHtml = u.applied
            ? '<span class="tag-applied">ZASTOSOWANA</span>'
            : '<span class="tag-pending">OCZEKUJĄCA</span>';
          tr.innerHTML = `
            <td><strong>${u.version}</strong></td>
            <td>${u.title}<div class="muted">${u.description || ''}</div></td>
            <td><code>${fileList}</code></td>
            <td>${statusHtml}</td>
            <td>
              <button class="primary" onclick="apiAction('/api/updates/apply', { version: '${u.version}' })">Zastosuj</button>
              <button onclick="apiAction('/api/updates/rollback', { version: '${u.version}' })">Rollback</button>
            </td>
          `;
          tbody.appendChild(tr);
        }

        document.getElementById('logsBox').textContent = (st.logs || []).join('\\n');
        document.getElementById('stateBox').textContent = st.state_preview || 'Brak pliku stanu.';
        if (st.docs) {
          document.getElementById('docsBox').textContent = st.docs;
        }
      } catch (e) {
        console.error(e);
      }
    }

    refreshAll();
    setInterval(refreshAll, 2000);
  </script>
</body>
</html>
"""


# ============================================================================
# Aktywny Mostek TCP (Active TCP Bridge)
# ============================================================================

class ActiveTcpBridge:
    def __init__(self, log_fn) -> None:
        self._log = log_fn
        self._lock = threading.RLock()
        self._running = False
        self._listen_addr = "127.0.0.1:9010"
        self._target_addr = "127.0.0.1:9000"
        self._sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._active_conns = 0
        self._total_conns = 0
        self._bytes_c2s = 0
        self._bytes_s2c = 0

    @staticmethod
    def _parse_addr(addr: str) -> tuple[str, int]:
        raw = addr.strip()
        if ":" not in raw:
            raise ValueError(f"Nieprawidłowy adres (oczekiwano host:port): {addr}")
        host, port_s = raw.rsplit(":", 1)
        host = host.strip() or "127.0.0.1"
        port = int(port_s.strip())
        if port <= 0 or port > 65535:
            raise ValueError(f"Nieprawidłowy port: {port}")
        return host, port

    def start(self, listen_addr: str, target_addr: str) -> tuple[bool, str]:
        with self._lock:
            if self._running:
                self.stop()

            l_host, l_port = self._parse_addr(listen_addr)
            t_host, t_port = self._parse_addr(target_addr)

            srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv_sock.bind((l_host, l_port))
            srv_sock.listen(64)
            srv_sock.settimeout(0.5)

            self._sock = srv_sock
            self._listen_addr = f"{l_host}:{l_port}"
            self._target_addr = f"{t_host}:{t_port}"
            self._running = True
            self._accept_thread = threading.Thread(
                target=self._accept_loop,
                args=(srv_sock, (t_host, t_port)),
                daemon=True,
            )
            self._accept_thread.start()
            self._log(f"[BRIDGE] Aktywny mostek uruchomiony: {self._listen_addr} -> {self._target_addr}")
            return True, f"Mostek aktywny na {self._listen_addr} -> {self._target_addr}"

    def stop(self) -> tuple[bool, str]:
        with self._lock:
            if not self._running:
                return True, "Mostek jest już zatrzymany."
            self._running = False
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        self._log("[BRIDGE] Aktywny mostek zatrzymany.")
        return True, "Mostek zatrzymany."

    def _accept_loop(self, srv_sock: socket.socket, target_tuple: tuple[str, int]) -> None:
        while True:
            with self._lock:
                if not self._running:
                    break
            try:
                client_conn, client_addr = srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            with self._lock:
                self._active_conns += 1
                self._total_conns += 1

            threading.Thread(
                target=self._handle_client,
                args=(client_conn, client_addr, target_tuple),
                daemon=True,
            ).start()

    def _handle_client(self, client_conn: socket.socket, client_addr: tuple[str, int], target_tuple: tuple[str, int]) -> None:
        upstream_conn: socket.socket | None = None
        try:
            upstream_conn = socket.create_connection(target_tuple, timeout=5.0)
            client_conn.settimeout(0.5)
            upstream_conn.settimeout(0.5)
            self._log(f"[BRIDGE] Połączenie {client_addr[0]}:{client_addr[1]} połączone z celem {target_tuple[0]}:{target_tuple[1]}")

            def pipe(src: socket.socket, dst: socket.socket, direction: str) -> None:
                while True:
                    with self._lock:
                        if not self._running:
                            break
                    try:
                        data = src.recv(4096)
                        if not data:
                            break
                        dst.sendall(data)
                        with self._lock:
                            if direction == "c2s":
                                self._bytes_c2s += len(data)
                            else:
                                self._bytes_s2c += len(data)
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            t1 = threading.Thread(target=pipe, args=(client_conn, upstream_conn, "c2s"), daemon=True)
            t2 = threading.Thread(target=pipe, args=(upstream_conn, client_conn, "s2c"), daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        except Exception as exc:
            self._log(f"[BRIDGE] Błąd połączenia {client_addr}: {exc}")
        finally:
            for s in (client_conn, upstream_conn):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
            with self._lock:
                if self._active_conns > 0:
                    self._active_conns -= 1

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "listen_addr": self._listen_addr,
                "target_addr": self._target_addr,
                "active_connections": self._active_conns,
                "total_connections": self._total_conns,
                "bytes_c2s": self._bytes_c2s,
                "bytes_s2c": self._bytes_s2c,
            }


# ============================================================================
# Automatyczny moduł uzupełniania składników w środowisku Termux
# ============================================================================

class TermuxEnvironmentBootstrap:
    """Wykrywa środowisko Termux i automatycznie uzupełnia wymagane pakiety systemowe."""

    REQUIRED_PKGS = [
        "golang",
        "python",
        "openssl",
        "android-tools",
    ]

    def __init__(self, log_fn) -> None:
        self._log = log_fn

    def is_termux(self) -> bool:
        prefix = os.environ.get("PREFIX", "")
        return bool(
            os.environ.get("TERMUX_VERSION")
            or "/data/data/com.termux" in prefix
            or Path("/data/data/com.termux").exists()
        )

    def detect_status(self) -> dict[str, Any]:
        is_tx = self.is_termux()
        pkg_bin = shutil.which("pkg")
        apt_bin = shutil.which("apt-get") or shutil.which("apt")
        tools = {
            "go": shutil.which("go") is not None,
            "python3": shutil.which("python3") is not None,
            "openssl": shutil.which("openssl") is not None,
            "zipalign": shutil.which("zipalign") is not None,
            "apksigner": shutil.which("apksigner") is not None,
            "pkg": pkg_bin is not None,
        }
        return {
            "is_termux": is_tx,
            "prefix": os.environ.get("PREFIX", ""),
            "termux_version": os.environ.get("TERMUX_VERSION", ""),
            "pkg_manager": pkg_bin or apt_bin or "brak",
            "tools": tools,
            "all_core_ready": tools["go"] and tools["python3"],
        }

    def ensure_components(self, extra_pkgs: list[str] | None = None) -> tuple[bool, str]:
        status = self.detect_status()
        if not status["is_termux"]:
            msg = (
                f"Wykryto środowisko standardowe (nie-Termux). "
                f"Narzędzia: go={status['tools']['go']}, python3={status['tools']['python3']}, "
                f"zipalign={status['tools']['zipalign']}, apksigner={status['tools']['apksigner']}."
            )
            self._log(f"[TERMUX-AUTO] {msg}")
            return True, msg

        self._log("[TERMUX-AUTO] Wykryto środowisko Termux — rozpoczynam automatyczne uzupełnianie składników...")
        missing_cmds: list[str] = []
        if not status["tools"]["go"]:
            missing_cmds.append("golang")
        if not status["tools"]["python3"]:
            missing_cmds.append("python")
        if not status["tools"]["openssl"]:
            missing_cmds.append("openssl")
        if not (status["tools"]["zipalign"] and status["tools"]["apksigner"]):
            missing_cmds.append("android-tools")

        pkg_queue: list[str] = []
        for p in missing_cmds + (extra_pkgs or []):
            clean = p.strip()
            if clean and clean not in pkg_queue:
                pkg_queue.append(clean)

        if not pkg_queue:
            self._log("[TERMUX-AUTO] Wszystkie kluczowe składniki Termux są już zainstalowane.")
            return True, "Wszystkie składniki Termux są już zainstalowane."

        pkg_bin = shutil.which("pkg")
        apt_bin = shutil.which("apt-get") or shutil.which("apt")

        if pkg_bin:
            update_cmd = [pkg_bin, "update", "-y"]
            install_cmd = [pkg_bin, "install", "-y", *pkg_queue]
        elif apt_bin:
            update_cmd = [apt_bin, "update", "-y"]
            install_cmd = [apt_bin, "install", "-y", *pkg_queue]
        else:
            err = "Nie znaleziono menedżera pakietów 'pkg' ani 'apt' w środowisku Termux."
            self._log(f"[TERMUX-AUTO] {err}")
            return False, err

        try:
            self._log(f"[TERMUX-AUTO] Aktualizacja repozytoriów: {' '.join(update_cmd)}")
            subprocess.run(update_cmd, capture_output=True, text=True, timeout=240, check=False)

            self._log(f"[TERMUX-AUTO] Instalacja pakietów: {' '.join(install_cmd)}")
            res = subprocess.run(install_cmd, capture_output=True, text=True, timeout=600)
            for line in ((res.stdout or "") + "\n" + (res.stderr or "")).splitlines():
                if line.strip():
                    self._log(f"[TERMUX-PKG] {line.strip()}")

            if res.returncode != 0:
                return False, f"Instalacja pakietów w Termux zakończyła się kodem {res.returncode}."

            self._log(f"[TERMUX-AUTO] Pomyślnie uzupełniono pakiety: {', '.join(pkg_queue)}")
            return True, f"Uzupełniono składniki Termux: {', '.join(pkg_queue)}"
        except Exception as exc:
            self._log(f"[TERMUX-AUTO] Błąd uzupełniania składników Termux: {exc}")
            return False, str(exc)


# ============================================================================
# Automatyczny moduł kontekstu hostów domyślnych na podstawie dokumentacji i raportów
# ============================================================================

class DefaultHostsContextManager:
    """Buduje, aktualizuje i udostępnia kontekst hostów domyślnych na bazie dokumentacji i raportów."""

    def __init__(self, project_root: Path, listen_addr: str, log_fn) -> None:
        self.project_root = project_root
        self.listen_addr = listen_addr
        self._log = log_fn
        self.config_dir = self.project_root / "config"
        self.hosts_file = self.config_dir / "default_hosts.json"
        self.report_file = self.project_root / "data" / "hosts_context_report.json"

    def _deep_merge(self, base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        result = dict(base)
        for k, v in override.items():
            if isinstance(v, dict) and isinstance(result.get(k), dict):
                result[k] = self._deep_merge(result[k], v)
            else:
                result[k] = v
        return result

    def sync_from_docs_and_reports(self, force_reset: bool = False) -> dict[str, Any]:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        (self.project_root / "data").mkdir(parents=True, exist_ok=True)

        ctx = json.loads(json.dumps(DEFAULT_HOSTS_CONTEXT))
        if not force_reset and self.hosts_file.exists():
            try:
                existing = json.loads(self.hosts_file.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    ctx = self._deep_merge(ctx, existing)
            except Exception as exc:
                self._log(f"[HOSTS-CTX] Nie udało się wczytać istniejącego pliku hostów, odtwarzam domyślny: {exc}")

        # Uzupełnienie na podstawie aktywnego adresu nasłuchu serwera oraz raportów
        if ":" in self.listen_addr:
            h, p_str = self.listen_addr.rsplit(":", 1)
            client_h = "127.0.0.1" if h in ("", "0.0.0.0", "::") else h
            try:
                client_p = int(p_str)
                ctx["local_private_server"]["bind_addr"] = self.listen_addr
                ctx["local_private_server"]["client_host"] = client_h
                ctx["local_private_server"]["client_port"] = client_p
                ctx["active_bridge"]["default_target_addr"] = f"{client_h}:{client_p}"
                ctx["apk_patcher_defaults"]["default_host"] = client_h
                ctx["apk_patcher_defaults"]["default_port"] = client_p
            except ValueError:
                pass

        # Odczyt wersji z dokumentacji/manifestu, jeśli dostępny
        manifest_path = self.project_root / "updates" / "manifest.json"
        if manifest_path.exists():
            try:
                man = json.loads(manifest_path.read_text(encoding="utf-8"))
                if man.get("current_version"):
                    ctx["version"] = str(man["current_version"])
            except Exception:
                pass

        # Odczyt raportu z działania serwera, jeśli istnieje
        state_path = self.project_root / "data" / "dr_v169_state.json"
        discovered_hosts: list[str] = []
        readme_path = self.project_root / "README_DR_V169.md"
        if readme_path.exists():
            doc_txt = readme_path.read_text(encoding="utf-8")
            for token in ("127.0.0.1:9000", "127.0.0.1:9010", "localhost:9000"):
                if token in doc_txt and token not in discovered_hosts:
                    discovered_hosts.append(token)

        ctx["derived_from_docs_and_reports"] = {
            "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "state_file_present": state_path.exists(),
            "readme_present": readme_path.exists(),
            "discovered_endpoints": discovered_hosts,
        }

        self.hosts_file.write_text(json.dumps(ctx, indent=2, ensure_ascii=False), encoding="utf-8")
        self.report_file.write_text(
            json.dumps(
                {
                    "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "hosts_config": str(self.hosts_file),
                    "active_context": ctx,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self._log(f"[HOSTS-CTX] Uzupełniono kontekst hostów domyślnych ({self.hosts_file.name}).")
        return ctx

    def update_context(self, patch_data: dict[str, Any]) -> dict[str, Any]:
        current = self.sync_from_docs_and_reports(force_reset=False)
        merged = self._deep_merge(current, patch_data)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.hosts_file.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
        self._log("[HOSTS-CTX] Zaktualizowano kontekst hostów domyślnych.")
        return merged

    def load_context(self) -> dict[str, Any]:
        if not self.hosts_file.exists():
            return self.sync_from_docs_and_reports(force_reset=False)
        try:
            return json.loads(self.hosts_file.read_text(encoding="utf-8"))
        except Exception:
            return self.sync_from_docs_and_reports(force_reset=False)


# ============================================================================
# Menedżer projektu, aktualizacji, patchera APK oraz procesu serwera Go
# ============================================================================

class ServerUpdateManager:
    def __init__(self, project_root: Path, listen_addr: str = "0.0.0.0:9000") -> None:
        self.project_root = project_root.resolve()
        self.listen_addr = listen_addr
        self.save_file = self.project_root / "data" / "dr_v169_state.json"
        self.updates_dir = self.project_root / "updates"
        self.backups_dir = self.project_root / "backups"
        self.bin_dir = self.project_root / "bin"
        self.tools_dir = self.project_root / "tools"
        self.dist_dir = self.project_root / "dist"
        self.config_dir = self.project_root / "config"
        self.bin_path = self.bin_dir / ("dr_server.exe" if os.name == "nt" else "dr_server")
        self.apk_tool_path = self.tools_dir / "apk_patcher_tool.py"
        self.manifest_path = self.updates_dir / "manifest.json"
        self.readme_path = self.project_root / "README_DR_V169.md"

        self.lock = threading.RLock()
        self.proc: subprocess.Popen[str] | None = None
        self.started_at: float | None = None
        self.logs: list[str] = []
        self._log_thread: threading.Thread | None = None
        self.bridge = ActiveTcpBridge(self.append_log)
        self.termux = TermuxEnvironmentBootstrap(self.append_log)
        self.hosts_ctx = DefaultHostsContextManager(self.project_root, self.listen_addr, self.append_log)

    def append_log(self, msg: str) -> None:
        ts = dt.datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self.lock:
            self.logs.append(line)
            if len(self.logs) > 400:
                self.logs = self.logs[-400:]

    def scaffold_project(self, force: bool = False) -> None:
        dirs = [
            self.project_root,
            self.project_root / "cmd" / "server",
            self.project_root / "pkg" / "protocol",
            self.project_root / "data",
            self.updates_dir,
            self.backups_dir,
            self.bin_dir,
            self.tools_dir,
            self.dist_dir,
            self.config_dir,
        ]
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)

        files: dict[Path, str] = {
            self.project_root / "go.mod": GO_MOD_CONTENT,
            self.project_root / "cmd" / "server" / "main.go": MAIN_GO_CONTENT,
            self.project_root / "pkg" / "protocol" / "protocol_engine.go": PROTOCOL_ENGINE_GO,
            self.project_root / "pkg" / "protocol" / "session_manager.go": SESSION_MANAGER_GO,
            self.project_root / "pkg" / "protocol" / "auth_character_service.go": AUTH_CHARACTER_SERVICE_GO,
            self.project_root / "pkg" / "protocol" / "world_combat_service.go": WORLD_COMBAT_SERVICE_GO,
            self.project_root / "pkg" / "protocol" / "server_runtime.go": SERVER_RUNTIME_GO,
            self.apk_tool_path: APK_PATCHER_TOOL_PY,
            self.readme_path: README_DOC_MD,
            self.updates_dir / "update_1.69.1-hotfix1.json": SAMPLE_UPDATE_169_1,
            self.updates_dir / "update_1.69.2-event.json": SAMPLE_UPDATE_169_2,
        }

        created_count = 0
        for path, content in files.items():
            if force or not path.exists():
                path.write_text(content, encoding="utf-8")
                created_count += 1

        if force or not self.manifest_path.exists():
            initial_manifest = {
                "game": "Darkness Rises",
                "base_version": "1.69.0",
                "current_version": "1.69.0",
                "applied_versions": [],
                "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
            self.manifest_path.write_text(json.dumps(initial_manifest, indent=2), encoding="utf-8")

        self.hosts_ctx.sync_from_docs_and_reports(force_reset=force)
        self.append_log(f"Struktura projektu gotowa w {self.project_root} (zapisanych plików: {created_count}).")

    def run_apk_tool(
        self,
        action: str,
        apk_path: str,
        out_path: str,
        host: str,
        port: int,
        replace_lines: list[str],
    ) -> tuple[bool, str]:
        if not apk_path.strip():
            return False, "Podaj ścieżkę do pliku wejściowego .apk / .zip."
        if not self.apk_tool_path.exists():
            self.scaffold_project(force=False)

        if action == "inspect":
            cmd = [sys.executable, str(self.apk_tool_path), "inspect", apk_path.strip()]
        elif action == "patch":
            resolved_out = out_path.strip() or str(self.dist_dir / "dr_v169_local_patched.apk")
            if not os.path.isabs(resolved_out):
                resolved_out = str((self.project_root / resolved_out).resolve())
            cmd = [
                sys.executable,
                str(self.apk_tool_path),
                "patch",
                apk_path.strip(),
                "--out",
                resolved_out,
                "--host",
                host.strip() or "127.0.0.1",
                "--port",
                str(port or 9000),
            ]
            for r in replace_lines:
                if "=" in r:
                    cmd.extend(["--replace", r])
        else:
            return False, f"Nieznana akcja patchera APK: {action}"

        res = subprocess.run(cmd, cwd=str(self.project_root), capture_output=True, text=True, timeout=120)
        combined = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
        for line in combined.splitlines():
            if line.strip():
                self.append_log(f"[APK-PATCHER] {line.strip()}")

        if res.returncode != 0:
            return False, (res.stderr or res.stdout or "Błąd narzędzia APK").strip()
        return True, f"Akcja '{action}' dla APK zakończona pomyślnie."

    def load_manifest(self) -> dict[str, Any]:
        if not self.manifest_path.exists():
            return {"base_version": "1.69.0", "current_version": "1.69.0", "applied_versions": []}
        return json.loads(self.manifest_path.read_text(encoding="utf-8"))

    def save_manifest(self, manifest: dict[str, Any]) -> None:
        manifest["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        self.manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    def list_updates(self) -> list[dict[str, Any]]:
        manifest = self.load_manifest()
        applied = set(manifest.get("applied_versions", []))
        items: list[dict[str, Any]] = []
        if not self.updates_dir.exists():
            return items

        for p in sorted(self.updates_dir.glob("update_*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                ver = str(data.get("version", p.stem))
                data["version"] = ver
                data["applied"] = ver in applied
                items.append(data)
            except Exception as exc:
                self.append_log(f"Błąd odczytu paczki {p.name}: {exc}")
        return items

    def create_update(self, version: str, title: str, description: str, files: dict[str, str]) -> dict[str, Any]:
        safe_ver = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in version.strip())
        if not safe_ver:
            raise ValueError("Nieprawidłowa nazwa wersji aktualizacji.")

        payload = {
            "version": safe_ver,
            "title": title.strip() or safe_ver,
            "description": description.strip(),
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "env_overrides": {},
            "files": files or {},
        }
        pkg_path = self.updates_dir / f"update_{safe_ver}.json"
        pkg_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        self.append_log(f"Utworzono paczkę aktualizacji: {safe_ver} ({pkg_path.name})")
        return payload

    def _snapshot_files(self, version: str, rel_paths: list[str]) -> Path:
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        snap_dir = self.backups_dir / f"{version}_{stamp}"
        snap_dir.mkdir(parents=True, exist_ok=True)
        meta: dict[str, Any] = {"version": version, "files": {}}

        for rel in rel_paths:
            target = (self.project_root / rel).resolve()
            if not str(target).startswith(str(self.project_root)):
                continue
            if target.exists() and target.is_file():
                digest = hashlib.sha256(target.read_bytes()).hexdigest()
                backup_file = snap_dir / rel
                backup_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup_file)
                meta["files"][rel] = {"existed": True, "sha256": digest}
            else:
                meta["files"][rel] = {"existed": False, "sha256": None}

        (snap_dir / "backup_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return snap_dir

    def apply_update(self, version: str) -> str:
        with self.lock:
            pkg_path = self.updates_dir / f"update_{version}.json"
            if not pkg_path.exists():
                raise FileNotFoundError(f"Nie znaleziono paczki aktualizacji dla wersji {version}")

            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
            files_map: dict[str, str] = pkg.get("files", {})
            rel_paths = list(files_map.keys())
            snap_dir = self._snapshot_files(version, rel_paths)

            for rel, content in files_map.items():
                target = (self.project_root / rel).resolve()
                if not str(target).startswith(str(self.project_root)):
                    raise ValueError(f"Niedozwolona ścieżka pliku: {rel}")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

            manifest = self.load_manifest()
            applied = list(manifest.get("applied_versions", []))
            if version not in applied:
                applied.append(version)
            manifest["applied_versions"] = applied
            manifest["current_version"] = version
            self.save_manifest(manifest)

            self.append_log(f"Zastosowano aktualizację {version} (kopia w {snap_dir.name}).")
            return f"Zastosowano aktualizację {version}. Zalecany Restart serwera."

    def rollback_update(self, version: str) -> str:
        with self.lock:
            candidates = sorted(self.backups_dir.glob(f"{version}_*"))
            if not candidates:
                raise FileNotFoundError(f"Brak kopii zapasowej dla wersji {version}")

            latest_snap = candidates[-1]
            meta_file = latest_snap / "backup_meta.json"
            if meta_file.exists():
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                for rel, info in meta.get("files", {}).items():
                    target = (self.project_root / rel).resolve()
                    if not str(target).startswith(str(self.project_root)):
                        continue
                    if info.get("existed"):
                        src = latest_snap / rel
                        if src.exists():
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(src, target)
                    else:
                        if target.exists():
                            target.unlink()

            manifest = self.load_manifest()
            applied = [v for v in manifest.get("applied_versions", []) if v != version]
            manifest["applied_versions"] = applied
            manifest["current_version"] = applied[-1] if applied else manifest.get("base_version", "1.69.0")
            self.save_manifest(manifest)

            self.append_log(f"Cofnięto aktualizację {version} z kopii {latest_snap.name}.")
            return f"Przywrócono stan sprzed aktualizacji {version}."

    def build_server(self) -> tuple[bool, str]:
        if shutil.which("go") is None:
            msg = "Brak 'go' w PATH — zainstaluj Go 1.22+ (w Termux: 'pkg install golang' lub użyj --auto-termux), aby skompilować binarkę serwera."
            self.append_log(msg)
            return False, msg

        self.bin_dir.mkdir(parents=True, exist_ok=True)
        cmd = ["go", "build", "-o", str(self.bin_path), "./cmd/server"]
        self.append_log(f"Kompilacja serwera: {' '.join(cmd)}")
        res = subprocess.run(
            cmd,
            cwd=str(self.project_root),
            capture_output=True,
            text=True,
            timeout=120,
        )
        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout or "Błąd kompilacji Go").strip()
            self.append_log(f"Błąd 'go build': {err_msg}")
            return False, err_msg

        self.append_log(f"Kompilacja zakończona sukcesem: {self.bin_path.name}")
        return True, "Kompilacja serwera Go zakończona sukcesem."

    def start_server(self) -> tuple[bool, str]:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return True, f"Serwer już działa (PID {self.proc.pid})."

            ok, build_msg = self.build_server()
            if not ok:
                return False, build_msg

            env = os.environ.copy()
            env["DR_LISTEN_ADDR"] = self.listen_addr
            env["DR_SAVE_PATH"] = str(self.save_file)

            self.proc = subprocess.Popen(
                [str(self.bin_path)],
                cwd=str(self.project_root),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            self.started_at = time.time()
            self.append_log(f"Uruchomiono serwer Darkness Rises (PID {self.proc.pid}) na {self.listen_addr}")

            self._log_thread = threading.Thread(target=self._reader_loop, args=(self.proc,), daemon=True)
            self._log_thread.start()
            return True, f"Serwer uruchomiony (PID {self.proc.pid})."

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        try:
            if proc.stdout is None:
                return
            for line in proc.stdout:
                clean = line.rstrip("\r\n")
                if clean:
                    self.append_log(clean)
        except Exception as exc:
            self.append_log(f"Błąd odczytu logów procesu: {exc}")

    def stop_server(self) -> tuple[bool, str]:
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                self.proc = None
                self.started_at = None
                return True, "Serwer jest już zatrzymany."

            pid = self.proc.pid
            self.append_log(f"Zatrzymywanie serwera (PID {pid})...")
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
            self.proc = None
            self.started_at = None
            self.append_log(f"Serwer (PID {pid}) zatrzymany.")
            return True, f"Serwer (PID {pid}) zatrzymany."

    def restart_server(self) -> tuple[bool, str]:
        self.stop_server()
        return self.start_server()

    def status_payload(self) -> dict[str, Any]:
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            pid = self.proc.pid if running and self.proc else None
            uptime = "—"
            if running and self.started_at:
                sec = int(time.time() - self.started_at)
                mins, rem = divmod(sec, 60)
                hrs, mins = divmod(mins, 60)
                uptime = f"{hrs:02d}:{mins:02d}:{rem:02d}"

            state_preview = "Brak zapisanego stanu na dysku."
            if self.save_file.exists():
                try:
                    raw = self.save_file.read_text(encoding="utf-8")
                    state_preview = raw[:4000] + ("\n... (obcięto)" if len(raw) > 4000 else "")
                except Exception as exc:
                    state_preview = f"Błąd odczytu stanu: {exc}"

            docs_text = self.readme_path.read_text(encoding="utf-8") if self.readme_path.exists() else README_DOC_MD

            return {
                "project_root": str(self.project_root),
                "save_file": str(self.save_file),
                "server": {
                    "running": running,
                    "pid": pid,
                    "uptime": uptime,
                    "listen_addr": self.listen_addr,
                },
                "bridge": self.bridge.stats(),
                "termux": self.termux.detect_status(),
                "hosts_context": self.hosts_ctx.load_context(),
                "manifest": self.load_manifest(),
                "updates": self.list_updates(),
                "logs": list(self.logs),
                "state_preview": state_preview,
                "docs": docs_text,
            }


# ============================================================================
# Serwer HTTP panelu zarządzania
# ============================================================================

def make_handler(mgr: ServerUpdateManager):
    class AdminHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, code: int, html: str) -> None:
            raw = html.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send_html(200, DASHBOARD_HTML)
                return
            if parsed.path == "/api/status":
                self._send_json(200, mgr.status_payload())
                return
            self._send_json(404, {"ok": False, "message": "Not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                body = {}

            try:
                if parsed.path == "/api/server/start":
                    ok, msg = mgr.start_server()
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                elif parsed.path == "/api/server/stop":
                    ok, msg = mgr.stop_server()
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                elif parsed.path == "/api/server/restart":
                    ok, msg = mgr.restart_server()
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                elif parsed.path == "/api/server/build":
                    ok, msg = mgr.build_server()
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                elif parsed.path == "/api/bridge/start":
                    ok, msg = mgr.bridge.start(
                        str(body.get("listen_addr", "127.0.0.1:9010")),
                        str(body.get("target_addr", "127.0.0.1:9000")),
                    )
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                elif parsed.path == "/api/bridge/stop":
                    ok, msg = mgr.bridge.stop()
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                elif parsed.path == "/api/termux/ensure":
                    extra = body.get("extra_pkgs") if isinstance(body.get("extra_pkgs"), list) else []
                    ok, msg = mgr.termux.ensure_components([str(x) for x in extra])
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                elif parsed.path == "/api/hosts/sync":
                    force_reset = bool(body.get("force_reset", False))
                    ctx = mgr.hosts_ctx.sync_from_docs_and_reports(force_reset=force_reset)
                    self._send_json(200, {"ok": True, "message": "Zsynchronizowano kontekst hostów domyślnych.", "hosts_context": ctx})
                elif parsed.path == "/api/hosts/update":
                    patch_obj = body.get("patch") if isinstance(body.get("patch"), dict) else {}
                    ctx = mgr.hosts_ctx.update_context(patch_obj)
                    self._send_json(200, {"ok": True, "message": "Zaktualizowano kontekst hostów domyślnych.", "hosts_context": ctx})
                elif parsed.path in ("/api/apk/inspect", "/api/apk/patch"):
                    act = "inspect" if parsed.path.endswith("/inspect") else "patch"
                    ok, msg = mgr.run_apk_tool(
                        action=act,
                        apk_path=str(body.get("apk_path", "")),
                        out_path=str(body.get("out_path", "")),
                        host=str(body.get("host", "127.0.0.1")),
                        port=int(body.get("port", 9000)),
                        replace_lines=body.get("replace_lines") if isinstance(body.get("replace_lines"), list) else [],
                    )
                    self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                elif parsed.path == "/api/updates/create":
                    pkg = mgr.create_update(
                        version=str(body.get("version", "")),
                        title=str(body.get("title", "")),
                        description=str(body.get("description", "")),
                        files=body.get("files") if isinstance(body.get("files"), dict) else {},
                    )
                    self._send_json(200, {"ok": True, "message": f"Utworzono paczkę {pkg['version']}", "update": pkg})
                elif parsed.path == "/api/updates/apply":
                    ver = str(body.get("version", ""))
                    msg = mgr.apply_update(ver)
                    self._send_json(200, {"ok": True, "message": msg})
                elif parsed.path == "/api/updates/rollback":
                    ver = str(body.get("version", ""))
                    msg = mgr.rollback_update(ver)
                    self._send_json(200, {"ok": True, "message": msg})
                else:
                    self._send_json(404, {"ok": False, "message": "Unknown endpoint"})
            except Exception as exc:
                mgr.append_log(f"Błąd akcji {parsed.path}: {exc}")
                self._send_json(400, {"ok": False, "message": str(exc)})

    return AdminHandler


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def main() -> int:
    parser = argparse.ArgumentParser(description="Darkness Rises v1.69.0 All-in-One Generator, Bridge, APK Tool & Manager")
    parser.add_argument("--project-dir", default="./dr_v169_server", help="Katalog docelowy projektu serwera")
    parser.add_argument("--tcp-addr", default="0.0.0.0:9000", help="Adres nasłuchu TCP serwera gry")
    parser.add_argument("--panel-host", default="127.0.0.1", help="Host panelu WWW zarządzania")
    parser.add_argument("--panel-port", type=int, default=8080, help="Port panelu WWW zarządzania")
    parser.add_argument("--bridge-listen", default="", help="Opcjonalny adres nasłuchu aktywnego mostka TCP (np. 127.0.0.1:9010)")
    parser.add_argument("--bridge-target", default="", help="Adres docelowy aktywnego mostka TCP (domyślnie z kontekstu hostów)")
    parser.add_argument("--auto-termux", action="store_true", help="Automatycznie wykryj Termux i zainstaluj brakujące składniki")
    parser.add_argument("--sync-hosts", action="store_true", help="Wymuś odświeżenie kontekstu hostów domyślnych z dokumentacji i raportów")
    parser.add_argument("--force", action="store_true", help="Nadpisz istniejące pliki szkieletu projektu")
    parser.add_argument("--no-panel", action="store_true", help="Tylko wygeneruj strukturę plików bez uruchamiania panelu")
    parser.add_argument("--auto-start", action="store_true", help="Automatycznie uruchom serwer Go po starcie")
    args = parser.parse_args()

    mgr = ServerUpdateManager(project_root=Path(args.project_dir), listen_addr=args.tcp_addr)
    if args.auto_termux:
        mgr.termux.ensure_components()

    mgr.scaffold_project(force=args.force)
    hosts_ctx = mgr.hosts_ctx.sync_from_docs_and_reports(force_reset=args.sync_hosts)

    bridge_target = args.bridge_target or str(
        hosts_ctx.get("active_bridge", {}).get("default_target_addr", "127.0.0.1:9000")
    )
    if args.bridge_listen:
        mgr.bridge.start(args.bridge_listen, bridge_target)

    if args.no_panel:
        if args.auto_start:
            ok, msg = mgr.start_server()
            print(msg)
            return 0 if ok else 1
        print(f"Wygenerowano projekt w: {mgr.project_root}")
        return 0

    if args.auto_start:
        mgr.start_server()

    httpd = ThreadingHTTPServer((args.panel_host, args.panel_port), make_handler(mgr))
    print(f"[PANEL] Darkness Rises v1.69.0 Manager działa na http://{args.panel_host}:{args.panel_port}")
    print(f"[PANEL] Katalog projektu: {mgr.project_root}")
    print(f"[PANEL] Dokumentacja: {mgr.readme_path}")
    print(f"[PANEL] Narzędzie APK: {mgr.apk_tool_path}")
    print("[PANEL] Naciśnij Ctrl+C, aby zatrzymać panel, mostek i serwer.")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[PANEL] Zamykanie...")
    finally:
        mgr.bridge.stop()
        mgr.stop_server()
        httpd.server_close()

    return 0


if __name__ == "__main__":
    sys.exit(main())